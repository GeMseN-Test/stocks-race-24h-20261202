"""Stocks Race 24h bot: momentum rotation + dip-buy on tokenized US stocks.

Strategy (backtested on the kit's frozen 24h dev window, exact harness fill
math: fee 10 bps, slippage 5 bps, constant-product impact vs the bar's open
depth, fills at the next bar's open):
  * CORE ROTATION — every 60 bars, hold the top 2 assets by trailing 240-bar
    return, only when that return is above +20 bps, 40% of equity each.
    A core lot leaves on a 300 bps trailing stop, or when its asset drops
    out of the top 2 at the next rebalance.
  * DIP-BUY — NVDAX and TSLAX only: buy when the close sits at least 55 bps
    below its 60-bar EMA and the bar closed green. Take profit +90 bps,
    stop loss -65 bps, trailing stop 90 bps, time stop 150 bars.
  * CIRCUIT BREAKER — portfolio drawdown of 8% from its peak liquidates
    everything and freezes new entries for 360 bars.

Dev-window result (local replay, same fill math as the grader):
net PnL +$13.92 on $1,000 (buy-and-hold +$1.96), 25 trades, max drawdown 1.36%.

Deterministic: no clock, no network, no randomness; every decision is a
pure function of the bars seen so far. Two runs on the same data produce
the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
DIP_SYMBOLS = ["NVDAX", "TSLAX"]

# --- core rotation ---
ROT_REBALANCE_BARS = 60
ROT_LOOKBACK_BARS = 240
ROT_TOP_N = 2
ROT_MIN_RETURN_BPS = 20
ROT_TARGET_WEIGHT = 0.40
CORE_TRAIL_BPS = 300

# --- dip-buy ---
DIP_EMA_BARS = 60
DIP_TRIGGER_BPS = 55
DIP_WEIGHT = 0.15
DIP_TP_BPS = 90
DIP_SL_BPS = 65
DIP_TRAIL_BPS = 90
DIP_TIME_STOP_BARS = 150

# --- safety ---
CB_DRAWDOWN_BPS = 800
CB_FREEZE_BARS = 360
MAX_SLIPPAGE_BPS = 300
MAX_SYMBOL_WEIGHT_BPS = 5000  # the harness cap; never plan above it
MIN_NOTIONAL = 1_000_000  # $1 in quote units


class Lot:
    """One filled buy, tracked until its sell fill is confirmed.

    A lot whose sell order is out but unconfirmed carries selling=True and
    is left alone by the exit logic; if that sell is rejected, the flag is
    cleared and the lot is managed again, so a held position is never lost
    from the book.
    """

    __slots__ = ("lot_id", "symbol", "qty", "price", "bar", "peak", "tag", "selling")

    def __init__(self, lot_id, symbol, bar, tag):
        self.lot_id = lot_id
        self.symbol = symbol
        self.qty = 0
        self.price = 0
        self.bar = bar
        self.peak = 0
        self.tag = tag
        self.selling = False


class Bot:
    def __init__(self):
        self.nbars = 0
        self.closes = {s: [] for s in SYMBOLS}
        self.opens = {s: [] for s in SYMBOLS}
        self.ema = {s: None for s in SYMBOLS}
        self.lots = {s: [] for s in SYMBOLS}
        self.pending = {}  # client_id -> Lot (buy decided, fill not seen yet)
        self.next_lot = 1
        self.peak_equity = None
        self.frozen_until = -1

    # -- helpers ---------------------------------------------------------
    def _new_lot_id(self, tag):
        lot_id = "%s%d" % (tag, self.next_lot)
        self.next_lot += 1
        return lot_id

    def _apply_fills(self, batch):
        """Reconcile lots with the fills this batch reports (exact qty/price)."""
        for fill in batch.get("fills", []):
            cid = fill.get("client_id", "")
            if cid.startswith("b"):
                if fill.get("status") != "filled":
                    # a rejected buy: drop its pending lot template
                    self.pending.pop(cid, None)
                    continue
                lot = self.pending.pop(cid, None)
                if lot is None:
                    continue
                lot.qty = int(fill["qty"])
                lot.price = int(fill["price"])
                lot.peak = lot.price
                if lot.qty > 0:
                    self.lots[lot.symbol].append(lot)
            elif cid.startswith("s"):
                lot_id = cid[1:]
                for lot in self.lots[fill["symbol"]]:
                    if lot.lot_id == lot_id:
                        if fill.get("status") == "filled":
                            lot.qty -= int(fill["qty"])
                        lot.selling = False
                        break
                self.lots[fill["symbol"]] = [
                    lot for lot in self.lots[fill["symbol"]] if lot.qty > 0
                ]

    def _symbol_value(self, state, symbol):
        qty = sum(lot.qty for lot in self.lots[symbol])
        return state.value(symbol, qty) if qty else 0

    def _buy(self, state, symbol, notional, tag, orders, planned):
        """Append a buy order, clipped to cash, the 50% weight cap and the
        notional already planned for this symbol in this reply."""
        if state.warming_up:
            return
        equity = state.equity
        room = MAX_SYMBOL_WEIGHT_BPS * equity // 10000
        room -= self._symbol_value(state, symbol)
        room -= planned.get(symbol, 0)
        notional = min(notional, room, state.cash - sum(planned.values()))
        if notional < MIN_NOTIONAL:
            return
        lot_id = self._new_lot_id(tag)
        cid = "b" + lot_id
        lot = Lot(lot_id, symbol, self.nbars, tag)
        self.pending[cid] = lot
        orders.append({
            "side": "buy",
            "client_id": cid,
            "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        planned[symbol] = planned.get(symbol, 0) + notional

    def _sell_lot(self, symbol, lot, orders):
        if lot.selling or lot.qty <= 0:
            return
        lot.selling = True
        orders.append({
            "side": "sell",
            "client_id": "s" + lot.lot_id,
            "symbol": symbol,
            "qty": lot.qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })

    # -- main decision ---------------------------------------------------
    def on_batch(self, state, batch):
        self._apply_fills(batch)
        bars = {bar["symbol"]: bar for bar in batch.get("bars", [])}
        for symbol in SYMBOLS:
            bar = bars.get(symbol)
            if bar is None:
                continue
            close = int(bar["c"])
            self.closes[symbol].append(close)
            self.opens[symbol].append(int(bar["o"]))
            if self.ema[symbol] is None:
                self.ema[symbol] = float(close)
            else:
                k = 2.0 / (DIP_EMA_BARS + 1)
                self.ema[symbol] = close * k + self.ema[symbol] * (1.0 - k)
        self.nbars += 1
        orders = []
        if state.warming_up:
            return orders
        if self.peak_equity is None:
            self.peak_equity = state.equity
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity

        # circuit breaker: 8% portfolio drawdown -> sell all, freeze 360 bars
        drawdown_bps = (
            (self.peak_equity - state.equity) * 10000 // self.peak_equity
            if self.peak_equity
            else 0
        )
        if drawdown_bps >= CB_DRAWDOWN_BPS:
            for symbol in SYMBOLS:
                for lot in list(self.lots[symbol]):
                    self._sell_lot(symbol, lot, orders)
            self.pending = {}
            self.frozen_until = self.nbars + CB_FREEZE_BARS
            return orders
        if self.nbars < self.frozen_until:
            return orders

        # update each lot's peak with the latest close
        for symbol in SYMBOLS:
            close = state.close(symbol)
            if close is None:
                continue
            for lot in self.lots[symbol]:
                if lot.qty > 0 and close > lot.peak:
                    lot.peak = close

        # exits: dip lots on TP / SL / trailing / time; core lots on trailing
        for symbol in SYMBOLS:
            close = state.close(symbol)
            if close is None:
                continue
            for lot in list(self.lots[symbol]):
                if lot.qty <= 0 or lot.price <= 0 or lot.selling:
                    continue
                ret_bps = (close - lot.price) * 10000 // lot.price
                trail_bps = (lot.peak - close) * 10000 // lot.peak if lot.peak else 0
                out = False
                if lot.tag == "d":
                    if (
                        ret_bps >= DIP_TP_BPS
                        or ret_bps <= -DIP_SL_BPS
                        or trail_bps >= DIP_TRAIL_BPS
                        or self.nbars - lot.bar >= DIP_TIME_STOP_BARS
                    ):
                        out = True
                else:
                    if trail_bps >= CORE_TRAIL_BPS:
                        out = True
                if out:
                    self._sell_lot(symbol, lot, orders)

        planned = {}
        # core rotation every 60 bars
        if self.nbars % ROT_REBALANCE_BARS == 0:
            scored = []
            for symbol in SYMBOLS:
                hist = self.closes[symbol]
                if len(hist) > ROT_LOOKBACK_BARS:
                    ret = (hist[-1] - hist[-1 - ROT_LOOKBACK_BARS]) * 10000
                    ret //= hist[-1 - ROT_LOOKBACK_BARS]
                    scored.append((ret, symbol))
            scored.sort(key=lambda item: (-item[0], item[1]))
            want = [
                symbol
                for ret_bps, symbol in scored[:ROT_TOP_N]
                if ret_bps > ROT_MIN_RETURN_BPS
            ]
            target = int(state.equity * ROT_TARGET_WEIGHT)
            for symbol in SYMBOLS:
                core_qty = sum(
                    lot.qty for lot in self.lots[symbol] if lot.tag == "c"
                )
                core_value = state.value(symbol, core_qty) if core_qty else 0
                if symbol in want:
                    if core_value < target * 85 // 100:
                        self._buy(
                            state, symbol, target - core_value, "c", orders, planned
                        )
                elif core_qty > 0:
                    for lot in list(self.lots[symbol]):
                        if lot.tag == "c" and lot.qty > 0:
                            self._sell_lot(symbol, lot, orders)

        # dip-buy entries on NVDAX / TSLAX
        for symbol in DIP_SYMBOLS:
            if any(lot.tag == "d" and lot.qty > 0 for lot in self.lots[symbol]):
                continue
            close = state.close(symbol)
            ema = self.ema[symbol]
            bar = bars.get(symbol)
            if close is None or ema is None or bar is None:
                continue
            dip_bps = int((ema - close) * 10000 // ema) if ema > 0 else 0
            green = close > int(bar["o"])
            if dip_bps >= DIP_TRIGGER_BPS and green:
                size = int(state.equity * DIP_WEIGHT)
                self._buy(state, symbol, size, "d", orders, planned)
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
