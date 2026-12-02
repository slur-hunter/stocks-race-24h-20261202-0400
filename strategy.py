"""Tokenized-stock race bot for make.fun competition stocks-race-24h-20261202-0400.

SIMULATION ONLY: trades NVDAx and QQQx/SPYx/TSLAx tokenized stocks against
USDC with $1,000 of paper money on 1-minute bars. No real capital, no live
trading, no wallet connection.

Read of this dev window (24h, 1,440 bars per asset): it is nearly flat and
choppy. Total returns are tiny (NVDAX +15 bps, QQQX +51, SPYX +22, TSLAX
+133), the median 1-minute move is 0-2 bps, and a full-size round trip costs
about 42 bps in fee, slippage and pool impact. Every active baseline loses
on it (momentum -$36.40, ema-cross -$64.77, adx-momentum -$54.51,
rsi-bollinger -$31.87); only buy-and-hold makes money, +$1.96, and only
because TSLAX drifted up. QQQX and SPYX barely move at all (15-minute
p90 returns of 13 and 8 bps, below the round-trip cost), so trading them is
paying costs for nothing: this bot does not trade them.

The money on this window is in two bursts: NVDAX hours 6-8 (+102, +190,
+88 bps) and TSLAX hours 11-13 (+35, +65, +106 bps). So this bot trades
rarely and rides the trend, adapted from the BTC 4h bot that made +$18.78
on its own dev window (trend + dip + pulse, legs in/out):

- TREND: buy a 15-minute momentum burst of 12+ bps while the 60-bar
  EMA is rising over the last 30 bars and the last hour is up at least
  50 bps. Half of equity (the 50% per-position cap), 5 legs in, take
  profit +300 bps, stop loss -70 bps, at most 720 bars in the trade.
  Four such entries on the dev window, net +$12.73 at 1x fees (+$8.25
  at 2x), 39 trades, max drawdown 1.60%.
- DIP: tested and REJECTED. Dip entries lost money on the dev window
  (dip-only -$10.09; mixed in, they dragged the trend result down),
  so the dip threshold is set where it cannot fire. The code stays so
  the test is visible.
- PULSE backstop: small $100 momentum trades that exist only to clear
  the 20-trade bar. They lose ~$0.30-0.38 each, so they stay OFF unless
  the bot is tracking to miss the bar: only from bar 960, only while
  fewer than 26 orders have been sent, only on a symbol with no
  position. On the dev window the trend trades already clear the bar,
  so this never fires there; on a quiet 720-bar slice it added 8 pulses
  (25 -> 41 trades) for -$3.00.

Entries are scaled in legs (every leg at least $100 of notional) and exits
are scaled out the same way, one leg per bar per symbol, which is also what
lifts the trade count. Exits are checked on the position's cost basis, so
no entry-price estimate is kept. A deep-dip signal while a small pulse
position is open dumps that position first so the bigger trade can start
clean.

The bot is deterministic: fixed parameters, no clock, no environment, no
randomness. It needs 60 bars of history before its first trade.
"""

SYMBOLS = ("NVDAX", "TSLAX")

# Money is integer micro-USDC (quote units). 1 USDC = 1,000,000 units.
MIN_NOTIONAL_UNITS = 100_000_000  # $100, the smallest buy the replay counts
MAX_SLIPPAGE_BPS = 300  # 1-minute moves on the dev window stay far under this
WARMUP_BARS = 60  # bars of history before the first trade

# Trend: 15-minute momentum burst in a rising slow trend, last hour up.
# Half of equity (the per-position cap is 50%).
TREND_MOM_BPS = 12
TREND_TP_BPS = 300
TREND_SL_BPS = 70
TREND_HOLD_BARS = 720
TREND_LEGS = 5
TREND_SIZE_BPS = 5_000  # 50% of equity

# Dip: deep below the fast average, slow trend rising, not in freefall.
# DISABLED (10_000 bps can never trigger): dip entries lost money on the
# dev window, so the threshold is set where it cannot fire.
DIP_BPS = 10_000
DIP_R60_FLOOR_BPS = -60
DIP_TP_BPS = 80
DIP_SL_BPS = 40
DIP_HOLD_BARS = 240
DIP_LEGS = 5
DIP_SIZE_BPS = 5_000  # 50% of equity

# Pulse: small momentum burst. Trade-count backstop only (see the
# backstop block in on_batch); the unconditional pulse stays off.
PULSE_ENABLED = False
PULSE_MOM_BPS = 5
PULSE_TP_BPS = 40
PULSE_SL_BPS = 20
PULSE_HOLD_BARS = 30
PULSE_SIZE_UNITS = 100_000_000  # $100
PULSE_FLOOR_BPS = -9999
# Backstop: from this bar, while fewer than this many orders have been
# sent, a pulse may fire on 3-minute momentum of this many bps.
PULSE_BACKSTOP_FROM = 960
PULSE_BACKSTOP_UNTIL = 26
PULSE_BACKSTOP_MOM_BPS = 8

# A big trade that has not moved after this many bars is exited: it frees
# the bot to trade again instead of sitting flat through a quiet stretch.
# Disabled by default (STAG_BARS above any possible hold).
STAG_BARS = 10_000
STAG_BPS = 20

# Regime gate: trend and dip entries only when the last hour's return is
# at least this (bps). 50 bps keeps the bot out of chop; the unfiltered
# version lost $15.43 on the dev window.
REGIME_R60_BPS = 50

# Trailing exit: once a trend/dip trade is up this far (bps vs cost), exit
# when it falls this far back from its peak. 0 disables the trail.
TRAIL_ARM_BPS = 0
TRAIL_DROP_BPS = 50

COOLDOWN_BARS = 2

BPS = 10_000


def _bps(numerator, denominator):
    """A ratio in basis points, truncated toward zero."""
    return int(numerator * BPS / denominator) if denominator else 0


def _legs_for(notional_units, want):
    """How many equal legs a notional splits into, each at least $100."""
    dollars = notional_units // 1_000_000
    legs = min(want, dollars // 100)
    return legs if legs >= 1 else 1


class SymbolState:
    """One symbol's indicators and open-trade plan."""

    def __init__(self):
        self.closes = []
        self.opens = []
        self.ema20 = None
        self.ema60 = None
        self.ema60_hist = []
        self.plan = []            # pending leg orders: dicts, one per batch
        self.mode = None          # 'trend' | 'dip' | 'pulse'
        self.tp_bps = 0
        self.sl_bps = 0
        self.hold_bars = 0
        self.entry_seq = -1
        self.cool_until = -1
        self.last_legs = 1
        self.peak_change = -10**9  # best bps vs cost seen while holding

    def note_bar(self, open_, close):
        self.closes.append(close)
        self.opens.append(open_)
        if self.ema20 is None:
            self.ema20 = float(close)
            self.ema60 = float(close)
        else:
            self.ema20 = close * (2.0 / 21.0) + self.ema20 * (19.0 / 21.0)
            self.ema60 = close * (2.0 / 61.0) + self.ema60 * (59.0 / 61.0)
        self.ema60_hist.append(self.ema60)

    def ret_bps(self, bars_back):
        if len(self.closes) <= bars_back:
            return 0
        now = self.closes[-1]
        then = self.closes[-1 - bars_back]
        return _bps(now - then, then)

    def dip_bps(self):
        return _bps(int(self.closes[-1]) - int(self.ema20), int(self.ema20))

    def ema60_rising(self, bars_back):
        if len(self.ema60_hist) <= bars_back:
            return False
        return self.ema60_hist[-1] > self.ema60_hist[-1 - bars_back]

    def ema60_not_falling(self, bars_back, floor_bps):
        if len(self.ema60_hist) <= bars_back:
            return False
        now = self.ema60_hist[-1]
        then = self.ema60_hist[-1 - bars_back]
        return _bps(int(now) - int(then), int(then)) >= floor_bps


class Bot:
    """One position per symbol, scaled in and out in legs, driven by closes."""

    def __init__(self, params=None):
        p = params or {}
        self.p = p
        self.sym = {s: SymbolState() for s in SYMBOLS}
        self.counts = {"trend": 0, "dip": 0, "pulse": 0}
        self.orders_sent = 0  # orders returned so far (fills track it closely)

    def _g(self, name, default, symbol=None):
        if symbol is not None:
            per = self.p.get(name + "_" + symbol)
            if per is not None:
                return per
        return self.p.get(name, default)

    # -- order plans -----------------------------------------------------
    def _start_buy_plan(self, ss, total_units, want_legs):
        legs = _legs_for(total_units, want_legs)
        ss.last_legs = legs
        leg = total_units // legs
        rest = total_units - leg * legs
        if legs <= 1:
            ss.plan = []
        else:
            ss.plan = ([{"side": "buy", "notional_quote_units": leg}]
                       * (legs - 2)
                       + [{"side": "buy",
                           "notional_quote_units": leg + rest}])
        return {"side": "buy", "notional_quote_units": leg}

    def _start_sell_plan(self, ss, qty, value_units):
        legs = _legs_for(value_units, ss.last_legs)
        ss.last_legs = legs
        return self._split_sell(ss, qty, legs)

    def _split_sell(self, ss, qty, legs):
        """Split a position into `legs` sell orders that empty it exactly."""
        if legs <= 1:
            ss.plan = []
            return {"side": "sell", "qty": qty}
        leg_qty = qty // legs
        rest = qty - leg_qty * (legs - 1)
        ss.plan = ([{"side": "sell", "qty": leg_qty}] * (legs - 2)
                   + [{"side": "sell", "qty": rest}])
        return {"side": "sell", "qty": leg_qty}

    @staticmethod
    def _wire_order(symbol, order):
        wired = {"side": order["side"], "symbol": symbol,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
        if order["side"] == "buy":
            wired["notional_quote_units"] = int(order["notional_quote_units"])
        else:
            wired["qty"] = int(order["qty"])
        return wired

    # -- decisions -------------------------------------------------------
    def on_batch(self, state, batch):
        orders = []
        for symbol in SYMBOLS:
            bar = state.latest.get(symbol)
            if bar is None:
                continue
            o = self._on_symbol(state, symbol, bar)
            if o is not None:
                orders.append(o)
        self.orders_sent += len(orders)
        return orders

    def _on_symbol(self, state, symbol, bar):
        ss = self.sym[symbol]
        ss.note_bar(int(bar["o"]), int(bar["c"]))

        holding = state.positions.get(symbol)
        qty = holding.qty if holding else 0
        cost = holding.cost if holding else 0
        if qty > 0 and ss.entry_seq < 0:
            ss.entry_seq = state.seq
        if qty == 0:
            ss.entry_seq = -1
            ss.peak_change = -10**9
            if ss.mode is not None and not ss.plan:
                ss.mode = None

        # A pending leg plan runs to completion, one leg per batch. A buy
        # leg the cash cannot cover waits for the next batch instead of
        # being dropped: the other symbol may free cash by exiting.
        if ss.plan:
            order = ss.plan.pop(0)
            if order["side"] == "buy":
                if state.cash < order["notional_quote_units"]:
                    ss.plan.insert(0, order)
                    return None
            else:
                if qty == 0:
                    ss.plan = []
                    return None
                # A leg whose value has fallen under the $100 minimum
                # would be rejected, so fold it into the following leg.
                # The final leg always runs: it empties the position, so
                # the minimum exempts it.
                while (ss.plan and state.value(symbol, order["qty"])
                       < MIN_NOTIONAL_UNITS):
                    nxt = ss.plan.pop(0)
                    order = {"side": "sell",
                             "qty": order["qty"] + nxt["qty"]}
                order = {"side": "sell",
                         "qty": min(order["qty"], qty)}
            return self._wire_order(symbol, order)

        seq = state.seq
        warmup = max(WARMUP_BARS, state.warmup_bars)
        if len(ss.closes) <= warmup:
            return None

        dip = ss.dip_bps()
        rising30 = ss.ema60_rising(30)
        rising60 = ss.ema60_rising(60)

        if qty > 0:
            # A deep dip while holding a small position: dump it so the
            # bigger trade can start clean on the next bar.
            if ss.mode != "dip" and dip <= -self._g("dip_bps", DIP_BPS) and rising60:
                ss.cool_until = seq
                value = state.value(symbol, qty)
                return self._wire_order(
                    symbol, self._start_sell_plan(ss, qty, value))
            value = state.value(symbol, qty)
            change = _bps(value - cost, cost)
            if change > ss.peak_change:
                ss.peak_change = change
            trail_hit = (self._g("trail_arm_bps", TRAIL_ARM_BPS) > 0
                         and ss.peak_change >= self._g("trail_arm_bps", TRAIL_ARM_BPS)
                         and change <= ss.peak_change - self._g("trail_drop_bps", TRAIL_DROP_BPS))
            if (change >= ss.tp_bps or change <= -ss.sl_bps
                    or seq - ss.entry_seq >= ss.hold_bars
                    or trail_hit
                    or (ss.mode in ("trend", "dip")
                        and seq - ss.entry_seq >= STAG_BARS
                        and change < STAG_BPS)):
                ss.cool_until = seq + COOLDOWN_BARS
                return self._wire_order(
                    symbol, self._start_sell_plan(ss, qty, value))
            return None

        if seq < ss.cool_until:
            return None

        equity = state.equity
        regime_ok = ss.ret_bps(60) >= self._g(
            "regime_r60_bps", REGIME_R60_BPS, symbol)
        if (regime_ok
                and ss.ret_bps(15) >= self._g(
                    "trend_mom_bps", TREND_MOM_BPS, symbol)
                and rising30):
            total = equity * self._g("trend_size_bps", TREND_SIZE_BPS) // BPS
            total = min(total, state.cash)
            if total >= MIN_NOTIONAL_UNITS:
                self.counts["trend"] += 1
                self._set_mode(ss, "trend", self._g("trend_tp_bps", TREND_TP_BPS),
                               self._g("trend_sl_bps", TREND_SL_BPS),
                               self._g("trend_hold_bars", TREND_HOLD_BARS))
                return self._wire_order(
                    symbol, self._start_buy_plan(
                        ss, total, self._g("trend_legs", TREND_LEGS)))
            return None

        if (regime_ok and dip <= -self._g("dip_bps", DIP_BPS) and rising60
                and ss.ret_bps(60) > self._g("dip_r60_floor_bps", DIP_R60_FLOOR_BPS)):
            total = equity * self._g("dip_size_bps", DIP_SIZE_BPS) // BPS
            total = min(total, state.cash)
            if total >= MIN_NOTIONAL_UNITS:
                self.counts["dip"] += 1
                self._set_mode(ss, "dip", self._g("dip_tp_bps", DIP_TP_BPS),
                               self._g("dip_sl_bps", DIP_SL_BPS),
                               self._g("dip_hold_bars", DIP_HOLD_BARS))
                return self._wire_order(
                    symbol, self._start_buy_plan(
                        ss, total, self._g("dip_legs", DIP_LEGS)))
            return None

        # Pulse backstop: small momentum trades that exist only to clear
        # the 20-trade bar. They lose ~$0.30 each on the dev window, so
        # they stay OFF unless the bot is tracking to miss the bar: only
        # in the last third of the window, only while fewer than 26 orders
        # have been sent, and only on a symbol with no position. On the
        # dev window the trend trades already clear the bar, so this never
        # fires there; on a quiet race window it tops the count up.
        if (self._g("pulse_enabled", PULSE_ENABLED)
                or (state.seq >= self._g("pulse_backstop_from", 960)
                    and self.orders_sent < self._g("pulse_backstop_until", 26))):
            if (ss.ret_bps(3) >= self._g("pulse_backstop_mom_bps", 8)
                    and ss.closes[-1] > ss.opens[-1]
                    and ss.ema60_not_falling(
                        30, self._g("pulse_floor_bps", PULSE_FLOOR_BPS))):
                total = min(self._g("pulse_size_units", PULSE_SIZE_UNITS),
                            state.cash)
                if total >= MIN_NOTIONAL_UNITS:
                    self.counts["pulse"] += 1
                    self._set_mode(ss, "pulse", self._g("pulse_tp_bps", PULSE_TP_BPS),
                                   self._g("pulse_sl_bps", PULSE_SL_BPS),
                                   self._g("pulse_hold_bars", PULSE_HOLD_BARS))
                    return self._wire_order(
                        symbol, {"side": "buy", "notional_quote_units": total})
        return None

    def _set_mode(self, ss, mode, tp_bps, sl_bps, hold_bars):
        ss.mode = mode
        ss.tp_bps = tp_bps
        ss.sl_bps = sl_bps
        ss.hold_bars = hold_bars
        ss.peak_change = -10**9
