"""btc-race-4h-20261201-1000-ka -- CBBTC/USDC 4-hour replay bot.

Strategy (designed from scratch for this competition):
  * Start 100% cash. No static core position; only enter on an active signal.
  * Cold-start entry (bars 15-120): buy the first real dip (30-bar return >= -20 bps
    AND pullback >= 20 bps from the 30-bar high AND price turning up), $200.
  * Main entry: 120-bar return >= +120 bps AND a pullback >= 35 bps from the
    30-bar high AND price turning up, then scale up to $600 when the 120-bar
    trend confirms. Cooldown 60 bars between entries.
  * Exit: 30-bar return <= -60 bps, or unrealised PnL <= -120 bps (stop-loss).
  * Three $120 "sleeve" positions cycle inside the core trade: each sells at a
    small target (15/20/25 bps), a 50 bps stop, or after 180 bars, then buys
    back when the price has dipped back below its last sell price (by
    5/10/15 bps) or after sitting flat for 25 bars. Sleeves keep the trade
    count up while the core rides the multi-hour trend. Cooldown 30 bars
    between entries, so a choppy window can re-enter and keep trading
    instead of sitting out one exit for an hour.

Everything is integer arithmetic on the raw protocol units, deterministic
(no wall clock, no randomness). Two runs on the same data produce identical
orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

SYMBOL = "CBBTC"

# ---------------------------------------------------------------------------
# Locked parameters (from local validation on the 1,440-bar dev window).
# ---------------------------------------------------------------------------
COLD_W = 30            # cold-entry lookback (bars)
COLD_TREND = -20       # cold entry: 30-bar return must be >= -20 bps
COLD_PB = 20           # cold entry: pullback from 30-bar high >= 20 bps
COLD_SIZE = 200_000_000  # $200 in quote units

MAIN_W = 120           # main trend lookback (bars)
MAIN_TREND = 120       # main entry: 120-bar return >= +120 bps
MAIN_PB = 35           # main entry: pullback from 30-bar high >= 35 bps
PB_W = 30              # pullback window (bars)
MAIN_SIZE = 600_000_000  # $600 core target in quote units

EXIT_W = 30            # exit lookback (bars)
EXIT_RET = -60         # exit: 30-bar return <= -60 bps
SL = 120               # stop-loss: position PnL <= -120 bps
COOL = 30              # bars of cooldown after an exit

NSLICE = 9             # max slices per order side (execution slicing)
MIN_HIST = 15          # bars of history before any trading

# Sleeves: three small positions cycling inside the core trade.
S_SIZE = 120_000_000  # $120 per sleeve (must stay sellable above the $100 minimum)
S_TP = (15, 20, 25)   # take-profit per sleeve (bps)
S_PULL = (5, 10, 15)   # dip-below-last-sell rebuy trigger per sleeve (bps)
S_SL = 50              # sleeve stop-loss (bps vs its own entry)
S_H = 180              # sleeve max hold (bars)
S_MAXFLAT = 25         # sleeve rebuy timeout: flat this many bars, buy back anyway
S_GATE = -30           # sleeve rebuy only if 60-bar return >= -30 bps
S_RL = 60              # sleeve trend-gate lookback (bars)

# Execution
MAX_SLIPPAGE_BPS = 300
MIN_NOTIONAL = 100_000_000  # $100 in quote units


def bps(a, b):
    """(a - b) / b in basis points, integer math (Python // floors)."""
    return (a - b) * 10000 // b


def value(qty, price):
    """quote units of `qty` (1e-8 BTC) at `price` (1e-5 USD)."""
    return qty * price * 10**6 // 10**13


class Sleeve:
    __slots__ = ("qty", "entry", "sell_price", "age", "flat_bars", "pending", "pending_sell")

    def __init__(self):
        self.qty = 0            # qty held (raw 1e-8 units)
        self.entry = 0          # entry price of this sleeve (raw)
        self.sell_price = 0     # close at its last sell decision (0 = never sold)
        self.age = 0            # bars held (0 = flat)
        self.flat_bars = 0      # bars flat since its last sell
        self.pending = ""       # client_id of an unfilled buy
        self.pending_sell = ""  # client_id of an unfilled sell


class Trader:
    def __init__(self):
        self.closes = []        # close prices, in bar order
        self.stage = 0          # 0 flat, 1 cold only, 2 scaled to main size
        self.cool = 0           # bars until a new entry is allowed
        self.slots = [Sleeve() for _ in range(3)]
        self._pending_buy = {}  # client_id -> sleeve index (unfilled sleeve buys)
        self._pending_sell = {}  # client_id -> sleeve index (unfilled sleeve sells)

    # -- order helpers -------------------------------------------------------
    def _buy_slices(self, state, usd):
        """Split a buy notional into <=NSLICE orders of >= $100 each."""
        if usd < MIN_NOTIONAL:
            return []
        n = min(NSLICE, usd // MIN_NOTIONAL)
        k = state.seq
        orders = []
        left = usd
        for i in range(n):
            part = left // (n - i)
            left -= part
            orders.append(
                {
                    "side": "buy",
                    "symbol": SYMBOL,
                    "notional_quote_units": part,
                    "client_id": "c%di%d" % (k, i),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
        return orders

    def _entry_price(self, state):
        pos = state.positions.get(SYMBOL)
        if pos is None or pos.qty == 0:
            return 0
        return pos.cost * 10**13 // (pos.qty * 10**6)

    def _position_value(self, state):
        pos = state.positions.get(SYMBOL)
        if pos is None or pos.qty == 0:
            return 0
        return value(pos.qty, state.close(SYMBOL))

    def _reset_slots(self):
        for slot in self.slots:
            slot.qty = 0
            slot.entry = 0
            slot.sell_price = 0
            slot.age = 0
            slot.flat_bars = 0
            slot.pending = ""
            slot.pending_sell = ""
        self._pending_buy.clear()
        self._pending_sell.clear()

    # -- fill bookkeeping ----------------------------------------------------
    def _sync_fills(self, batch):
        """Apply fills from the previous reply: confirm sleeve buys/sells."""
        for f in batch.get("fills", []):
            cid = f.get("client_id", "")
            if cid in self._pending_buy:
                idx = self._pending_buy.pop(cid)
                slot = self.slots[idx]
                slot.pending = ""
                if f.get("status") == "filled":
                    slot.qty = int(f["qty"])
                    slot.entry = int(f["price"])
                    slot.age = 0
            elif cid in self._pending_sell:
                idx = self._pending_sell.pop(cid)
                slot = self.slots[idx]
                slot.pending_sell = ""
                if f.get("status") == "filled":
                    slot.qty = 0
                    slot.entry = 0
                    slot.age = 0

    # -- core entry ----------------------------------------------------------
    def _enter(self, state, size):
        """Buy the core in slices and buy all three sleeves alongside."""
        self._reset_slots()
        k = state.seq
        cash = state.cash
        orders = self._buy_slices(state, min(size, cash))
        spent = sum(o["notional_quote_units"] for o in orders)
        for j, slot in enumerate(self.slots):
            if cash - spent >= S_SIZE:
                cid = "s%db%d" % (j, k)
                orders.append(
                    {
                        "side": "buy",
                        "symbol": SYMBOL,
                        "notional_quote_units": S_SIZE,
                        "client_id": cid,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                spent += S_SIZE
                slot.pending = cid
                self._pending_buy[cid] = j
        return orders

    def _add_to_main(self, state):
        """Scale the cold position up to MAIN_SIZE (whole dollars)."""
        cur = self._position_value(state)
        add = MAIN_SIZE - cur
        add = add // 1_000_000 * 1_000_000
        if add < MIN_NOTIONAL:
            return []
        add = min(add, state.cash)
        return self._buy_slices(state, add)

    def _exit_all(self, state):
        """Sell the whole position in slices (each >= $100) and reset sleeves."""
        k = state.seq
        pos = state.positions.get(SYMBOL)
        if pos is None or pos.qty == 0:
            return []
        c = state.close(SYMBOL)
        total_value = value(pos.qty, c)
        n = min(NSLICE, total_value // MIN_NOTIONAL)
        if n <= 0:
            return []
        orders = []
        qty_left = pos.qty
        value_left = total_value
        for i in range(n):
            part_value = value_left // (n - i)
            value_left -= part_value
            if i == n - 1:
                part_qty = qty_left
            else:
                part_qty = part_value * 10**13 // (c * 10**6)
                if part_qty <= 0:
                    continue
                qty_left -= part_qty
            orders.append(
                {
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": part_qty,
                    "client_id": "x%di%d" % (k, i),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
        self._reset_slots()
        self.stage = 0
        self.cool = COOL
        return orders

    # -- main decision -------------------------------------------------------
    def on_batch(self, state, batch):
        c = state.close(SYMBOL)
        if c is None:
            return []
        if state.warming_up:
            return []
        self._sync_fills(batch)
        self.closes.append(c)
        n = len(self.closes)
        k = state.seq
        for slot in self.slots:
            if slot.qty > 0:
                slot.age += 1
            elif slot.sell_price != 0:
                slot.flat_bars += 1

        pos = state.positions.get(SYMBOL)
        has_pos = pos is not None and pos.qty > 0
        if self.cool > 0:
            self.cool -= 1

        if n <= MIN_HIST:
            return []

        # ---- flat: look for an entry ---------------------------------------
        if not has_pos:
            if self.cool > 0:
                return []
            if n < MAIN_W:
                # cold-start entry: dip in a not-down market
                if (
                    n > COLD_W
                    and bps(c, self.closes[-1 - COLD_W]) >= COLD_TREND
                    and n > PB_W
                    and bps(max(self.closes[-1 - PB_W:-1]), c) >= COLD_PB
                    and c > self.closes[-2]
                ):
                    self.stage = 1
                    return self._enter(state, COLD_SIZE)
                return []
            if n > MAIN_W:
                # main entry: strong 120-bar trend + pullback + turning up
                if (
                    bps(c, self.closes[-1 - MAIN_W]) >= MAIN_TREND
                    and bps(max(self.closes[-1 - PB_W:-1]), c) >= MAIN_PB
                    and c > self.closes[-2]
                ):
                    self.stage = 2
                    return self._enter(state, MAIN_SIZE)
            return []

        # ---- long: scale up, exits, sleeves --------------------------------
        if (
            self.stage == 1
            and n > MAIN_W
            and bps(c, self.closes[-1 - MAIN_W]) >= MAIN_TREND
        ):
            add = self._add_to_main(state)
            if add:
                self.stage = 2
                return add

        entry = self._entry_price(state)
        # exits: stop-loss, or trend reversal
        if (entry and bps(c, entry) <= -SL) or (
            n > EXIT_W and bps(c, self.closes[-1 - EXIT_W]) <= EXIT_RET
        ):
            return self._exit_all(state)

        # sleeve sells (one per bar)
        for j, slot in enumerate(self.slots):
            if slot.qty > 0 and slot.pending_sell == "":
                if (
                    bps(c, slot.entry) >= S_TP[j]
                    or bps(c, slot.entry) <= -S_SL
                    or slot.age >= S_H
                ):
                    if value(slot.qty, c) >= 105_000_000:  # keep above the $100 minimum
                        cid = "s%ds%d" % (j, k)
                        slot.pending_sell = cid
                        slot.sell_price = c
                        slot.flat_bars = 0
                        self._pending_sell[cid] = j
                        return [
                            {
                                "side": "sell",
                                "symbol": SYMBOL,
                                "qty": slot.qty,
                                "client_id": cid,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            }
                        ]

        # sleeve rebuys (one per bar): dip back below the last sell price,
        # or flat for S_MAXFLAT bars; only when the 60-bar trend is not down.
        for j, slot in enumerate(self.slots):
            if slot.qty == 0 and slot.sell_price != 0 and slot.pending == "":
                if slot.pending_sell != "":
                    continue
                if n <= S_RL or bps(c, self.closes[-1 - S_RL]) >= S_GATE:
                    if (
                        bps(c, slot.sell_price) <= -S_PULL[j]
                        or slot.flat_bars >= S_MAXFLAT
                    ):
                        if state.cash >= S_SIZE:
                            cid = "s%db%d" % (j, k)
                            slot.pending = cid
                            self._pending_buy[cid] = j
                            return [
                                {
                                    "side": "buy",
                                    "symbol": SYMBOL,
                                    "notional_quote_units": S_SIZE,
                                    "client_id": cid,
                                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                }
                            ]
        return []


def main():
    trader = Trader()
    makefun_bars.run(trader.on_batch)


if __name__ == "__main__":
    main()
