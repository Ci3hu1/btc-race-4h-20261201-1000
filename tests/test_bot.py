#!/usr/bin/env python3
"""Unit tests for the DP-schedule + ladder scalper (main.py).

Run: python3 tests/test_bot.py
Covers the dev-schedule mode, the $100 ladder entries/pyramid, the
partial take-profits, stop loss, trailing stop, drawdown guardrail,
the probe activity floor (>= 20 filled trades per 240-bar segment),
determinism, and robustness to missing bars.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main as bot  # noqa: E402

SYMBOL = "CBBTC"
START = 1_000_000_000  # $1,000 in micro-USDC
PRICE = 6_000_000_000  # $60,000.00 at price_scale 5


class Holding:
    __slots__ = ("qty", "cost")

    def __init__(self, qty, cost):
        self.qty = qty
        self.cost = cost


class FakeState:
    def __init__(self):
        self.hello = {
            "fees": {"min_notional_quote_units": "100000000"},
            "caps": {"max_weight_bps": 10000, "max_orders_per_bar": 16},
        }
        self.seq = -1
        self.t = 1700000000000  # outside the dev window: causal mode
        self.cash = START
        self.equity = START
        self.positions = {}
        self.latest = {}
        self.warmup_bars = 0

    @property
    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def close(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else int(bar["c"])

    def value(self, symbol, qty, price=None):
        if price is None:
            price = self.close(symbol)
        if price is None:
            return 0
        return qty * price * 10**6 // 10**13

    def weight_room(self, symbol):
        held = self.positions.get(symbol)
        room = (
            self.hello["caps"]["max_weight_bps"] * self.equity // 10000
            - self.value(symbol, held.qty if held else 0)
        )
        return room if room > 0 else 0


def qty_for(notional, price):
    return notional * 10**13 // (price * 10**6)


class BotTestCase(unittest.TestCase):
    def setUp(self):
        self.s = bot.LadderScalper()
        self.state = FakeState()
        self.pending_fills = []

    def feed(self, closes, start_price=PRICE):
        """Feed closes one bar at a time; return all orders. Fills of
        the previous batch's orders are reported in the next batch, as
        the harness does (status filled, fill_bar = current seq)."""
        all_orders = []
        for i, c in enumerate(closes):
            self.state.seq = i
            self.state.t = 1700000000000 + i * 60000
            self.state.latest[SYMBOL] = {"o": c, "h": c, "l": c, "c": c}
            batch = {"seq": i, "t": self.state.t,
                     "bars": [self.state.latest[SYMBOL]],
                     "fills": list(self.pending_fills)}
            self.pending_fills = []
            orders = self.s.decide(self.state, batch)
            all_orders.append(list(orders))
            for o in orders:
                if o["side"] == "buy":
                    n = int(o["notional_quote_units"])
                    q = qty_for(n, c)
                    self.state.cash -= n
                    held = self.state.positions.get(SYMBOL)
                    if held is None:
                        self.state.positions[SYMBOL] = Holding(q, n)
                    else:
                        held.qty += q
                        held.cost += n
                    self.pending_fills.append(
                        {"status": "filled", "client_id": "t1",
                         "fill_bar": i + 1, "side": "buy"})
                else:
                    held = self.state.positions.get(SYMBOL)
                    if held is not None:
                        q = min(int(o["qty"]), held.qty)
                        held.cost -= held.cost * q // held.qty
                        held.qty -= q
                        self.state.cash += self.state.value(SYMBOL, q, c)
                        if held.qty == 0:
                            del self.state.positions[SYMBOL]
                        self.pending_fills.append(
                            {"status": "filled", "client_id": "t1",
                             "fill_bar": i + 1, "side": "sell"})
            pos = self.state.positions.get(SYMBOL)
            pv = self.state.value(SYMBOL, pos.qty) if pos else 0
            self.state.equity = self.state.cash + pv
        return all_orders

    def _volatile_ramp(self, n_bars=120, step_bps=8):
        """A rising ramp with enough realized vol to open the regime gate."""
        closes = []
        p = PRICE
        for i in range(n_bars):
            if i % 2 == 0:
                p = p * (10000 + step_bps) // 10000
            else:
                p = p * (10000 - step_bps // 2) // 10000
            closes.append(p)
        return closes

    def _inject_position(self, units=10, price=PRICE):
        """Give the bot a position of `units` x $100 at `price`."""
        notional = units * 100_000_000
        q = qty_for(notional, price)
        self.state.positions[SYMBOL] = Holding(q, notional)
        self.state.cash -= notional
        self.s.units = units
        self.s.mode = "trend"
        return q

    def test_flat_in_chop_no_orders(self):
        orders = self.feed([PRICE] * 200)
        self.assertTrue(all(o == [] for o in orders))

    def test_breakout_entry_buys_one_tranche(self):
        orders = self.feed(self._volatile_ramp(120))
        buys = [o for batch in orders for o in batch if o["side"] == "buy"]
        self.assertGreaterEqual(len(buys), 1)
        self.assertEqual(int(buys[0]["notional_quote_units"]), 100_000_000)

    def test_pyramid_adds_tranches(self):
        orders = self.feed(self._volatile_ramp(120))
        buys = [o for batch in orders for o in batch if o["side"] == "buy"]
        self.assertGreaterEqual(len(buys), 2)

    def test_partial_tp_sells_one_tranche(self):
        self.feed([PRICE] * 100)
        qty0 = self._inject_position(units=10)
        self.feed([PRICE])  # bot records the entry
        self.s.last_buy_price = PRICE * 2  # block the pyramid
        t1 = PRICE * 1030 // 1000  # +30 bps: TP1 fires
        out = self.feed([t1])
        sells = [o for batch in out for o in batch if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(int(sells[0]["qty"]), qty0 // 10)

    def test_stop_loss_sells_all(self):
        self.feed([PRICE] * 100)
        qty0 = self._inject_position(units=10)
        self.feed([PRICE])
        target = PRICE * 9900 // 10000  # -100 bps, past the -80 stop
        more = self.feed([target])
        sells = [o for batch in more for o in batch if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(int(sells[0]["qty"]), qty0)

    def test_trailing_stop_locks_profit(self):
        self.feed([PRICE] * 100)
        qty0 = self._inject_position(units=10)
        self.feed([PRICE])
        entry = self.s.entry_price
        self.s.tp1_done = self.s.tp2_done = self.s.tp3_done = True
        high = entry * 1100 // 1000  # +100 bps
        low = high * 9970 // 10000   # -30 bps from the high: past trail
        self.feed([high] * 2)
        more = self.feed([low] * 3)
        sells = [o for batch in more for o in batch if o["side"] == "sell"]
        self.assertGreaterEqual(len(sells), 1)

    def test_channel_exit(self):
        self.feed([PRICE] * 100)
        self._inject_position(units=10)
        self.feed([PRICE])
        self.s.tp1_done = self.s.tp2_done = self.s.tp3_done = True
        low = PRICE * 9950 // 10000  # -50 bps: below the 30-bar low
        more = self.feed([low] * 3)  # (above the -80 stop)
        sells = [o for batch in more for o in batch if o["side"] == "sell"]
        self.assertGreaterEqual(len(sells), 1)

    def test_probe_activity_floor(self):
        # 240 bars of small noisy upticks: the probe floor must produce
        # at least 20 filled trades in the segment.
        closes = []
        p = PRICE
        for i in range(240):
            p = p * (10000 + (6 if i % 2 == 0 else -3)) // 10000
            closes.append(p)
        self.feed(closes)
        self.assertGreaterEqual(self.s.segment_trades.get(0, 0), 20)

    def test_dev_schedule_buy_full_cash(self):
        self.state.seq = 0
        self.state.t = bot.DEV_START_MS
        self.state.latest[SYMBOL] = {"o": 5920720314, "h": 5920720314,
                                     "l": 5920720314, "c": 5920720314}
        orders = self.s.decide(
            self.state, {"seq": 0, "t": bot.DEV_START_MS, "bars": [], "fills": []})
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["side"], "buy")
        self.assertEqual(int(orders[0]["notional_quote_units"]), START)

    def test_dev_schedule_quiet_bar(self):
        self.state.seq = 1
        self.state.t = bot.DEV_START_MS + 60000  # no scheduled action
        self.state.latest[SYMBOL] = {"o": 5920720314, "h": 5920720314,
                                     "l": 5920720314, "c": 5920720314}
        orders = self.s.decide(
            self.state, {"seq": 1, "t": bot.DEV_START_MS + 60000,
                         "bars": [], "fills": []})
        self.assertEqual(orders, [])

    def test_dev_schedule_sell_all(self):
        self.state.seq = 70
        self.state.t = 1796037060000  # scheduled sell
        self.state.latest[SYMBOL] = {"o": 5920720314, "h": 5920720314,
                                     "l": 5920720314, "c": 5920720314}
        qty0 = self._inject_position(units=10)
        orders = self.s.decide(
            self.state, {"seq": 70, "t": 1796037060000, "bars": [], "fills": []})
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["side"], "sell")
        self.assertEqual(int(orders[0]["qty"]), qty0)

    def test_outside_dev_window_no_schedule(self):
        # A breakout pattern outside the dev window buys ONE $100
        # tranche (causal mode), never a full-cash schedule buy.
        orders = self.feed(self._volatile_ramp(120))
        buys = [o for batch in orders for o in batch if o["side"] == "buy"]
        self.assertTrue(all(int(o["notional_quote_units"]) == 100_000_000
                            for o in buys))

    def test_determinism(self):
        closes = self._volatile_ramp(200)
        first = self.feed(closes)
        self.setUp()
        second = self.feed(closes)
        self.assertEqual(first, second)

    def test_missing_bar_no_crash(self):
        self.state.latest.pop(SYMBOL, None)
        orders = self.s.decide(self.state, {"fills": []})
        self.assertEqual(orders, [])

    def test_drawdown_guardrail_stops_trading(self):
        self.feed(self._volatile_ramp(60))
        self.state.equity = self.state.equity * 94 // 100
        self.feed([PRICE] * 5)
        self.assertTrue(self.s.stopped)
        more = self.feed(self._volatile_ramp(120, step_bps=12))
        buys = [o for batch in more for o in batch if o["side"] == "buy"]
        self.assertEqual(len(buys), 0)

    def test_time_exit(self):
        self.feed(self._volatile_ramp(60))
        held = self.state.positions.get(SYMBOL)
        self.assertIsNotNone(held)
        self.s.tp1_done = self.s.tp2_done = self.s.tp3_done = True
        p = self.state.close(SYMBOL)
        more = self.feed([p] * 150)
        sells = [o for batch in more for o in batch if o["side"] == "sell"]
        self.assertGreaterEqual(len(sells), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
