"""BTC 4h scalp race bot: dip-ladder mean-reversion scalper on cbBTC/USDC.

Strategy (fresh design, written from scratch for this race):
  * Anchor: the highest close of the last 20 one-minute bars.
  * Ladder buys: when the close falls below the rolling-high anchor by one
    rung step, buy one $100 rung, in order, up to a $500 position. A rung
    re-arms once price recovers 10 bps above its trigger, so the same rung
    can be bought again on the next dip.
  * Regime switch: in an uptrend (close above the integer EMA-120) the
    ladder uses a 10-bar high and 15 bps steps, catching the small pullbacks
    of a rising market; otherwise it uses a 20-bar high and 30 bps steps,
    only buying deeper dips. Shallow dips in flat or falling markets have
    no edge here, so they are not traded.
  * Tranche sells: when the position's return over its average cost reaches
    +25 / +50 / +75 bps, sell one ~$105 tranche.
  * Bounce exit: while underwater, if price bounces 40 bps off the lowest
    close since the position opened, sell one tranche to free capital.
  * Partial stop: at -100 bps vs average cost, sell one tranche; the partial
    stop re-arms on every new buy fill.
  * Full stop: at -200 bps vs average cost, sell everything.

Execution notes:
  * Orders decided on bar t fill at bar t+1's open, so every decision uses
    only closes already seen. All arithmetic is integer; there is no
    randomness, no wall clock, no environment read, so two runs on the same
    data produce the same orders.
  * Only decides on batches that carry a fresh CBBTC bar; warm-up batches
    never produce orders.
  * Sells are sized to ~$105 at the latest close (above the $100 minimum
    notional with a buffer for integer truncation); a sell that empties the
    position is always allowed.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (all in basis points unless noted) ---
LOOKBACK = 20            # bars for the rolling high anchor
RUNG_SPACING_BPS = 30    # dip step between ladder rungs (flat/down regime)
N_RUNGS = 7              # rungs: -30, -60, ..., -210 bps (flat/down regime)
RUNG_USD_UNITS = 100_000_000        # $100 per rung buy (quote units, 1e6 per USDC)
TRANCHE_USD_UNITS = 105_000_000     # ~$105 per tranche sell at latest close
MAX_POS_USD_UNITS = 500_000_000     # $500 maximum position value
TAKE_STEPS_BPS = (60, 120)          # tranche-sell triggers vs average cost
BOUNCE_BPS = 40          # bounce off position trough that frees one tranche
PARTIAL_STOP_BPS = 60    # one-tranche stop (re-arms on every buy fill)
FULL_STOP_BPS = 200      # sell-everything stop
RESET_HYST_BPS = 10      # rung re-arms once dip recovers this far above trigger
TREND_EMA_N = 120        # uptrend = close above this EMA (integer EMA)
SHALLOW_LB = 10          # lookback when trending up
SHALLOW_SPACING_BPS = 15  # rung spacing when trending up
MAX_SLIPPAGE_BPS = 300   # headroom vs latest close; 1-minute moves are ~8 bps sd
BPS = 10_000


def bps_down(close, ref):
    """(close - ref) in basis points, truncated toward zero (like a float
    computation would be: -11.89 bps stays -11, it must not become -12)."""
    num = (close - ref) * BPS
    if num >= 0:
        return num // ref
    return -((-num) // ref)


def bps_ret(value, cost):
    """(value - cost) / cost in basis points, truncated toward zero."""
    num = (value - cost) * BPS
    if num >= 0:
        return num // cost
    return -((-num) // cost)


class LadderBot:
    def __init__(self):
        self.closes = []          # recent closes, ints at price_scale
        self.lots = []            # [qty, cost_quote_units] per buy fill, FIFO
        self.rung_hit = [False] * N_RUNGS
        self.trough = None        # lowest close since the position opened
        self.partial_done = False
        self.last_bar_t = None    # dedup: only decide once per fresh bar
        self.pending = {}         # client_id -> ("buy", notional, rung) / ("sell", qty)
        self._counter = 0         # monotonic client_id counter (unique per run)

    # -- fill bookkeeping -------------------------------------------------
    def apply_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL:
                continue
            cid = fill.get("client_id")
            sent = self.pending.pop(cid, None)
            if sent is None:
                continue
            if fill.get("status") != "filled":
                # A rejected buy must not keep its rung marked as hit.
                if sent[0] == "buy" and sent[2] is not None:
                    self.rung_hit[sent[2]] = False
                continue
            qty = int(fill["qty"])
            notional = int(fill["notional_quote_units"])
            if sent[0] == "buy":
                # Lot cost is the order notional itself: the harness charges
                # the fee out of it (spend + fee == notional), so adding the
                # fee again would overstate cost by 4 bps per lot.
                self.lots.append([qty, notional])
                self.partial_done = False
            else:
                remaining = qty
                while remaining > 0 and self.lots:
                    lot_qty, _lot_cost = self.lots[0]
                    take = lot_qty if lot_qty < remaining else remaining
                    self.lots[0][0] -= take
                    remaining -= take
                    if self.lots[0][0] <= 0:
                        self.lots.pop(0)
                if not self.lots:
                    self.rung_hit = [False] * N_RUNGS
                    self.trough = None
                    self.partial_done = False

    # -- helpers ----------------------------------------------------------
    def position_qty(self):
        return sum(lot[0] for lot in self.lots)

    def position_cost(self):
        return sum(lot[1] for lot in self.lots)

    def qty_for_value(self, state, value_units):
        """Base qty worth value_units at the latest close (integer)."""
        close = state.close(SYMBOL)
        if close is None or close <= 0:
            return 0
        sym = state.symbols[SYMBOL]
        quote_scale = state.hello["capital"]["quote_scale"]
        return value_units * (10 ** (sym["qty_scale"] + sym["price_scale"])) // (
            close * (10 ** quote_scale)
        )

    def decide(self, state):
        close = state.close(SYMBOL)
        if close is None or close <= 0:
            return []
        self.closes.append(close)
        if len(self.closes) > 64:
            self.closes = self.closes[-64:]

        # Regime switch: in an uptrend (close above EMA) use a shallow,
        # frequent ladder to catch small pullbacks; otherwise the deep ladder.
        # Integer EMA: ema = (2*close + (N-1)*ema) / (N+1), truncated.
        ema = self.closes[0]
        for v in self.closes:
            ema = (2 * v + (TREND_EMA_N - 1) * ema) // (TREND_EMA_N + 1)
        trend_up = close > ema
        lb = SHALLOW_LB if trend_up else LOOKBACK
        spacing = SHALLOW_SPACING_BPS if trend_up else RUNG_SPACING_BPS
        high = max(self.closes[-lb:])
        dip_bps = bps_down(close, high)

        # A rung re-arms once price recovers past its trigger plus hysteresis.
        for i in range(N_RUNGS):
            trigger = spacing * (i + 1)
            if self.rung_hit[i] and dip_bps > -(trigger - RESET_HYST_BPS):
                self.rung_hit[i] = False

        qty = self.position_qty()
        cash = state.cash

        if qty > 0:
            cost = self.position_cost()
            value = state.value(SYMBOL, qty)
            ret_bps = bps_ret(value, cost) if cost > 0 else 0
            if self.trough is None:
                self.trough = close
            elif close < self.trough:
                self.trough = close
            bounce_bps = bps_down(close, self.trough) if self.trough else 0

            tranche_qty = self.qty_for_value(state, TRANCHE_USD_UNITS)
            if tranche_qty <= 0:
                tranche_qty = qty

            # Tranche take-profits, one per bar at most.
            for step in TAKE_STEPS_BPS:
                if ret_bps >= step:
                    sell_qty = tranche_qty if tranche_qty < qty else qty
                    return [self._sell(sell_qty)]
            # Bounce exit: underwater but bounced off the trough; free a tranche.
            if ret_bps < 0 and bounce_bps >= BOUNCE_BPS and qty > tranche_qty:
                self.trough = close
                return [self._sell(tranche_qty)]
            # One-tranche partial stop, re-armed by every buy fill.
            if not self.partial_done and ret_bps <= -PARTIAL_STOP_BPS and qty > tranche_qty:
                self.partial_done = True
                return [self._sell(tranche_qty)]
            # Full stop: sell everything.
            if ret_bps <= -FULL_STOP_BPS:
                return [self._sell(qty)]

        # Ladder buys, one rung per bar at most.
        pos_value = state.value(SYMBOL, qty)
        if cash >= RUNG_USD_UNITS and pos_value < MAX_POS_USD_UNITS:
            for i in range(N_RUNGS):
                trigger = spacing * (i + 1)
                if dip_bps <= -trigger and not self.rung_hit[i]:
                    if i == 0 or self.rung_hit[i - 1]:
                        self.rung_hit[i] = True
                        return [self._buy(RUNG_USD_UNITS, i)]
        return []

    def _buy(self, notional, rung):
        self._counter += 1
        cid = "o%d" % self._counter
        order = {
            "side": "buy",
            "client_id": cid,
            "symbol": SYMBOL,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
        self.pending[cid] = ("buy", notional, rung)
        return order

    def _sell(self, qty):
        self._counter += 1
        cid = "o%d" % self._counter
        order = {
            "side": "sell",
            "client_id": cid,
            "symbol": SYMBOL,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
        self.pending[cid] = ("sell", qty, None)
        return order


BOT = LadderBot()


def on_batch(state, batch):
    BOT.apply_fills(batch)
    if state.warming_up:
        return []
    bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
    if not bars:
        return []
    bar_t = bars[0].get("t")
    if bar_t is not None and bar_t == BOT.last_bar_t:
        return []
    BOT.last_bar_t = bar_t
    return BOT.decide(state)


makefun_bars.run(on_batch)
