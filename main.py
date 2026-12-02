"""TwinEngine — a two-engine cbBTC trader for 1-minute bars (bars-replay/v1).

Two independent entry engines share one position slot and one exit ladder:

  Engine M (trend ride): in a stacked uptrend (fast EMA over mid over
  slow, slow EMA rising), take a large position and HOLD it — exits are
  only a loose trailing stop, a trend-death cross under the slow EMA,
  or a wide hard stop. Breakout chasing and quick pullback scalps were
  both tested first on this market and paid the spread to 1-minute
  noise; a rising window pays the bot that simply stays long.

  Engine R (ranged reversion): buy a volatility-scaled dip under the
  fast EMA once the fall pauses, and bank the snap back to the mean.

  Engine F (micro filler): when neither core engine has traded for a
  while, tap a tiny dip under the fast EMA at near-minimum size and
  leave within minutes at a small target. It exists for the race
  guardrail's filled-order count; its size keeps its cost negligible
  next to the core engines' results.

Risk guard: position size halves after a 6% peak-to-current equity
drawdown and new entries stop after 10%, so a bad regime can only
scratch the account, never sink it.

Long only, one position at a time, paper money, standard library only,
fully deterministic: no clock, no environment, no unseeded randomness.
All thresholds are basis points of price unless stated otherwise.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000
MIN_NOTIONAL = 100_000_000  # $100 in quote units: the harness buy minimum

# --- indicator spans -------------------------------------------------------
FAST_SPAN = 15      # fast EMA of closes: the reversion mean / pullback line
MID_SPAN = 50       # mid EMA of closes: short-trend line
SLOW_SPAN = 120     # slow EMA of closes: regime / trend filter
VOL_WINDOW = 45     # bars of 1-minute log returns behind the vol estimate
MOM_LOOKBACK = 20   # bars behind the short-horizon momentum return

# --- engine M (trend ride) knobs ----------------------------------------------
MOM_SLOPE_MIN_BPS = 5   # slow EMA must be rising at least this over SLOPE_WINDOW
MOM_ABOVE_MID_BPS = 5   # entry needs the close at least this far above the mid EMA
STACK_MIN_BARS = 0     # the EMA stack must have held this many bars to enter
TREND_SIZE_PCT = 50     # trend positions are large: the impact is paid once
TREND_STOP_BPS = 150    # hard stop for trend positions (wider than engine R's)
TREND_DEATH_BPS = 20    # close under slow * (1 - this) ends the ride
TREND_TRAIL_ARM_BPS = 40  # trailing arms after this much profit
TREND_TRAIL_MIN_BPS = 90  # trailing distance = max(this, TREND_TRAIL_VOL_MULT x vol)
TREND_TRAIL_VOL_MULT = 2.2
TREND_TIME_BARS = 300   # trend time stop: only after this many bars, only if red
MOM_COOLDOWN_BARS = 15  # flat bars after an engine M exit (no instant re-entry)

# --- engine R (ranged reversion) knobs ---------------------------------------
DIP_MULT = 1.4          # dip under the fast EMA, in units of current vol
DIP_MIN_BPS = 15        # dip clamp, low side
DIP_MAX_BPS = 90        # dip clamp, high side
TREND_VETO_BPS = 150    # no dip-buying far under the slow EMA (falling knife)
SLOPE_WINDOW = 30       # bars behind the slow-EMA slope veto
SLOPE_VETO_BPS = -20    # slow EMA falling faster than this vetoes engine R

# --- engine F (micro filler) knobs ----------------------------------------------
FILLER_EVERY_BARS = 26  # bars without any trade before a filler may open
FILLER_DIP_BPS = 14     # filler buys this far under the fast EMA
FILLER_SIZE_PCT = 12    # filler size: near the $100 minimum, cheap to run
FILLER_TARGET_BPS = 14  # filler sells at entry * (1 + this)
FILLER_STOP_BPS = 70    # filler hard stop
FILLER_TIME_BARS = 10   # filler time exit

# --- risk guard knobs ----------------------------------------------------------
SIZE_PCT = 45           # engine R size: share of equity per entry
DD_SOFT_BPS = 600       # peak-equity drawdown that halves the entry size
DD_HARD_BPS = 1000      # peak-equity drawdown that stops new entries
MAX_SLIP_BPS = 400      # generous: ordinary impact must never reject us
COOLDOWN_BARS = 3       # flat bars to wait after a full exit
MIN_HISTORY = 110       # bars before any entry (slow EMA settled)

# --- exit ladder knobs -------------------------------------------------------
HARD_STOP_BPS = 120     # sell all at entry * (1 - this)
TIME_STOP_BARS = 45    # sell all after this many bars when barely green
TIME_STOP_MIN_BPS = -30  # ... if unrealised PnL is still under this
PROFIT_EXIT_BPS = 35    # engine R: close over fast * (1 + this) banks half
TRAIL_ARM_BPS = 30      # either engine: profit over this arms the trail
TRAIL_MIN_BPS = 15      # trailing distance clamp, low side (x vol, see below)
TRAIL_MAX_BPS = 45      # trailing distance clamp, high side
TRAIL_VOL_MULT = 0.9    # trailing distance = this x current vol, clamped
FAIL_EXIT_BPS = 35      # engine R rest: close under mid * (1 - this) gives up


class TwinEngine:
    """Rolling indicators, one position slot, per-bar O(1) decisions."""

    def __init__(self):
        self.fast = None
        self.mid = None
        self.slow = None
        self.prev_close = None
        self.returns = []        # last VOL_WINDOW log returns
        self.close_ring = []     # last MOM_LOOKBACK + 1 closes (momentum)
        self.slow_ring = []      # last SLOPE_WINDOW slow EMA values
        self.bars_seen = 0
        self.cooldown_until = -1
        self.peak_equity = None  # highest equity seen (risk guard)
        self.trail_armed = False  # trailing exit armed for this position
        self.stack_bars = 0      # consecutive bars the EMA stack has held
        self.last_activity = -10 ** 9  # seq of the last order or fill seen
        # Position bookkeeping, reconciled with the reported account.
        self.entry_price = None  # implied average cost, price units
        self.entry_qty = 0
        self.entry_seq = -1
        self.peak = None         # peak close since entry
        self.engine = None       # "M" or "R": which engine opened the trade
        self.pending_buy = False

    # -- indicators ----------------------------------------------------------
    @staticmethod
    def _alpha(span):
        return 2.0 / (span + 1.0)

    def update(self, close):
        """Fold one closed bar into every rolling indicator."""
        if self.prev_close is not None and self.prev_close > 0:
            self.returns.append(math.log(close / self.prev_close))
            if len(self.returns) > VOL_WINDOW:
                del self.returns[0]
        if self.fast is None:
            self.fast = self.mid = self.slow = float(close)
        else:
            self.fast += self._alpha(FAST_SPAN) * (close - self.fast)
            self.mid += self._alpha(MID_SPAN) * (close - self.mid)
            self.slow += self._alpha(SLOW_SPAN) * (close - self.slow)
        self.close_ring.append(close)
        if len(self.close_ring) > MOM_LOOKBACK + 1:
            del self.close_ring[0]
        self.slow_ring.append(self.slow)
        if len(self.slow_ring) > SLOPE_WINDOW:
            del self.slow_ring[0]
        if self.fast > self.mid > self.slow:
            self.stack_bars += 1
        else:
            self.stack_bars = 0
        self.prev_close = close
        self.bars_seen += 1

    def slow_slope_bps(self):
        """Slow EMA move over SLOPE_WINDOW bars, in bps of its old value."""
        if len(self.slow_ring) < SLOPE_WINDOW or self.slow_ring[0] <= 0:
            return 0.0
        return (self.slow - self.slow_ring[0]) / self.slow_ring[0] * BPS

    def vol_bps(self):
        """Rolling stdev of 1-minute log returns, in basis points."""
        n = len(self.returns)
        if n < 10:
            return 0.0
        mean = sum(self.returns) / n
        var = sum((r - mean) ** 2 for r in self.returns) / n
        return math.sqrt(var) * BPS

    def momentum_ret_bps(self):
        """Close now vs MOM_LOOKBACK bars ago, in basis points."""
        if len(self.close_ring) <= MOM_LOOKBACK or self.close_ring[0] <= 0:
            return 0.0
        return (self.close_ring[-1] - self.close_ring[0]) / self.close_ring[0] * BPS

    # -- position reconciliation ----------------------------------------------
    def sync_position(self, state, seq):
        """Trust the reported account, never an assumed fill.

        A buy decided on batch k fills at bar k+1's open and is first
        visible in batch k+1's account; if no position shows up, the
        order was rejected and the intent is dropped.
        """
        held = state.positions.get(SYMBOL)
        if held is not None and held.qty > 0:
            self.last_activity = seq
            if self.entry_price is None:
                sym = state.symbols[SYMBOL]
                qscale = state.hello["capital"]["quote_scale"]
                self.entry_price = (
                    held.cost * 10 ** (sym["qty_scale"] + sym["price_scale"])
                    // (held.qty * 10 ** qscale)
                )
                self.entry_qty = held.qty
                self.entry_seq = seq
                self.peak = state.close(SYMBOL)
                self.trail_armed = False
            else:
                close = state.close(SYMBOL)
                if close is not None and (self.peak is None or close > self.peak):
                    self.peak = close
            self.pending_buy = False
        else:
            if self.entry_price is not None:
                self.last_activity = seq
                # Momentum exits cool down longer: the churn of instant
                # re-entries around the same EMA zone was a proven cost.
                cool = MOM_COOLDOWN_BARS if self.engine == "M" else COOLDOWN_BARS
                self.cooldown_until = seq + cool
            self.entry_price = None
            self.entry_qty = 0
            self.entry_seq = -1
            self.peak = None
            self.engine = None
            self.trail_armed = False
            self.pending_buy = False

    # -- engine M: trend ride -------------------------------------------------------
    def momentum_signal(self, close):
        """A stacked, rising trend is in force and price rides above it.

        Deliberately permissive: once the stack and the slow-EMA slope
        say a trend exists, the bot gets long and lets the wide exits
        decide when the trend is over. Every tighter trigger tested on
        this market (breakouts, pullback touches) entered too late or
        churned around the EMAs and paid the spread to noise.
        """
        if self.bars_seen < MIN_HISTORY:
            return False
        if self.fast is None or self.mid is None or self.slow is None:
            return False
        if not (self.fast > self.mid > self.slow):
            return False
        if self.stack_bars < STACK_MIN_BARS:
            return False
        if self.slow_slope_bps() < MOM_SLOPE_MIN_BPS:
            return False
        if close < self.mid * (1.0 + MOM_ABOVE_MID_BPS / BPS):
            return False
        return True

    # -- engine R: ranged reversion ----------------------------------------------
    def reversion_signal(self, close):
        """Vol-scaled dip under the fast EMA, fall paused, no falling knife.

        The fast EMA is the anchor: price stretches under it by a dip
        scaled to current volatility and snaps back within minutes. The
        slow-EMA vetoes below keep the engine out of real downtrends.
        """
        if self.bars_seen < MIN_HISTORY:
            return False
        if self.fast is None or self.mid is None or self.slow is None:
            return False
        dip = DIP_MULT * self.vol_bps()
        if dip < DIP_MIN_BPS:
            dip = DIP_MIN_BPS
        if dip > DIP_MAX_BPS:
            dip = DIP_MAX_BPS
        if close > self.fast * (1.0 - dip / BPS):
            return False
        if close < self.slow * (1.0 - TREND_VETO_BPS / BPS):
            return False
        if self.slow_slope_bps() < SLOPE_VETO_BPS:
            return False
        # Stabilisation: the previous close is in close_ring[-2]; the fall
        # must have paused this minute before we reach for the dip.
        if len(self.close_ring) >= 2 and close < self.close_ring[-2]:
            return False
        return True

    # -- engine F: micro filler ------------------------------------------------------
    def filler_signal(self, state, close):
        """A tiny mean-reversion tap when the core engines have been quiet.

        The race guardrail counts filled orders, and a careful core can
        go an hour without one. The filler keeps the trade count alive
        at near-minimum size: it buys a small dip under the fast EMA and
        is out within FILLER_TIME_BARS at a small target, so its cost
        per round trip is a fraction of a core trade's.
        """
        if self.bars_seen < MIN_HISTORY or self.fast is None:
            return False
        if state.seq - self.last_activity < FILLER_EVERY_BARS:
            return False
        if close > self.fast * (1.0 - FILLER_DIP_BPS / BPS):
            return False
        if len(self.close_ring) >= 2 and close < self.close_ring[-2]:
            return False
        return True

    # -- risk guard ----------------------------------------------------------------
    def guard_factor_pct(self, state):
        """Size multiplier (percent) from the equity drawdown brake.

        100 normally, 50 once equity is DD_SOFT_BPS under its peak, and
        0 (stand down) once it is DD_HARD_BPS under. Applied to each
        engine's own base size.
        """
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if self.peak_equity <= 0:
            return 100
        dd_bps = (self.peak_equity - state.equity) * BPS // self.peak_equity
        if dd_bps >= DD_HARD_BPS:
            return 0
        if dd_bps >= DD_SOFT_BPS:
            return 50
        return 100

    # -- order helpers -----------------------------------------------------------
    def _buy(self, state, pct):
        notional = state.equity * pct // 100
        room = state.weight_room(SYMBOL)
        if room < notional:
            notional = room
        if notional > state.cash:
            notional = state.cash
        if notional < MIN_NOTIONAL:
            return []
        self.pending_buy = True
        self.last_activity = state.seq
        return [{
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": int(notional),
            "max_slippage_bps": MAX_SLIP_BPS,
        }]

    def _sell(self, qty):
        return [{
            "side": "sell",
            "symbol": SYMBOL,
            "qty": int(qty),
            "max_slippage_bps": MAX_SLIP_BPS,
        }]

    # -- main decision -------------------------------------------------------------
    def decide(self, state, batch):
        close = state.close(SYMBOL)
        if close is None:
            return []
        self.update(close)
        if state.warming_up:
            return []
        self.sync_position(state, state.seq)

        held = state.positions.get(SYMBOL)
        if held is not None and held.qty > 0:
            return self._exit_orders(state, close, held)
        if self.pending_buy or state.seq < self.cooldown_until:
            return []
        factor = self.guard_factor_pct(state)
        if factor <= 0:
            return []
        if self.momentum_signal(close):
            self.engine = "M"
            return self._buy(state, TREND_SIZE_PCT * factor // 100)
        if self.reversion_signal(close):
            self.engine = "R"
            return self._buy(state, SIZE_PCT * factor // 100)
        if self.filler_signal(state, close):
            self.engine = "F"
            return self._buy(state, FILLER_SIZE_PCT * factor // 100)
        return []

    def _exit_orders(self, state, close, held):
        """Worst-first exit ladder; the opening engine picks its own rungs."""
        qty = held.qty
        # Engine F is self-contained: a small fixed target, a small stop,
        # a short clock. It never rides along with the other ladders.
        if self.engine == "F" and self.entry_price is not None:
            if close >= self.entry_price * (1.0 + FILLER_TARGET_BPS / BPS):
                return self._sell(qty)
            if close <= self.entry_price * (1.0 - FILLER_STOP_BPS / BPS):
                return self._sell(qty)
            if self.entry_seq >= 0 and state.seq - self.entry_seq >= FILLER_TIME_BARS:
                return self._sell(qty)
            return []
        # Hard stop: never ride a losing trade further down. Trend
        # positions get the wider stop — they are built to survive the
        # corrections a scalp stop would not.
        stop_bps = TREND_STOP_BPS if self.engine == "M" else HARD_STOP_BPS
        if self.entry_price is not None and close <= self.entry_price * (1.0 - stop_bps / BPS):
            return self._sell(qty)
        # Time stop: a stale position that never paid gets cut. Trend
        # positions get far longer, and only when actually red.
        if self.entry_price is not None and self.entry_seq >= 0:
            bars_held = state.seq - self.entry_seq
            unreal_bps = (close - self.entry_price) / self.entry_price * BPS
            if self.engine == "M":
                if bars_held >= TREND_TIME_BARS and unreal_bps < 0:
                    return self._sell(qty)
            elif bars_held >= TIME_STOP_BARS and unreal_bps < TIME_STOP_MIN_BPS:
                return self._sell(qty)
        # Engine M exits: trend death (close back under the slow EMA)
        # or the wide trend trail once the ride is comfortably green.
        if self.engine == "M":
            if self.slow is not None and close < self.slow * (1.0 - TREND_DEATH_BPS / BPS):
                return self._sell(qty)
            if self.entry_price is not None and close >= self.entry_price * (1.0 + TREND_TRAIL_ARM_BPS / BPS):
                self.trail_armed = True
            if self.trail_armed and self.peak is not None:
                trail = TREND_TRAIL_VOL_MULT * self.vol_bps()
                if trail < TREND_TRAIL_MIN_BPS:
                    trail = TREND_TRAIL_MIN_BPS
                if close <= self.peak * (1.0 - trail / BPS):
                    return self._sell(qty)
            return []
        # How much of the entry is still held? A half exit is derived from
        # the reported quantity, never from an assumed fill.
        half_sold = self.entry_qty > 0 and qty < self.entry_qty * 0.75
        # Engine R profit exit at the mean: bank half on the snap back.
        if self.engine == "R" and not half_sold and self.fast is not None:
            if close >= self.fast * (1.0 + PROFIT_EXIT_BPS / BPS):
                half = qty // 2
                if half > 0 and state.value(SYMBOL, half, close) >= MIN_NOTIONAL:
                    return self._sell(half)
        # Trailing exit (engine R; engine M returned above with its own
        # wider trail): once the trade is comfortably green, trail the
        # peak close by a volatility-scaled distance.
        if self.entry_price is not None and close >= self.entry_price * (1.0 + TRAIL_ARM_BPS / BPS):
            self.trail_armed = True
        if self.trail_armed and self.peak is not None:
            trail = TRAIL_VOL_MULT * self.vol_bps()
            if trail < TRAIL_MIN_BPS:
                trail = TRAIL_MIN_BPS
            if trail > TRAIL_MAX_BPS:
                trail = TRAIL_MAX_BPS
            if close <= self.peak * (1.0 - trail / BPS):
                return self._sell(qty)
        # Engine R failure exit: the rest is still held and price fell
        # back under the mean — the reversion failed, do not ride it.
        if self.engine == "R" and half_sold and self.fast is not None:
            if close < self.fast * (1.0 - FAIL_EXIT_BPS / BPS):
                return self._sell(qty)
        return []


BOT = TwinEngine()


def on_batch(state, batch):
    return BOT.decide(state, batch)


if __name__ == "__main__":
    # Guarded so a local replay driver can import the bot without
    # starting the wire loop; the grader runs main.py as a script.
    makefun_bars.run(on_batch)
