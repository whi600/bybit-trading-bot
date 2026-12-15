from dataclasses import replace
from unittest import TestCase

from terminal.ema_chart_depth_check import Account, enter
from terminal.ema_chart_optimization import Config, Signal, Trade, fill_price, portfolio, settle
from terminal.execution_study import Book
from terminal.price_action_history import MINUTE


def setup(path, *, symbol="BTCUSDT", at=0):
    return Signal(symbol, at, 1, 99., 100., .20, None, 15, "rejection_wick", at+120*MINUTE, tuple(path))


class EMAChartOptimizationTests(TestCase):
    def test_limit_requires_trade_through_and_no_same_bar_profit(self):
        bar = (102., 105., 100., 103.)
        sig = setup([bar, (103., 103.5, 100., 102.)])
        self.assertEqual(fill_price(sig, "level_limit", 0., 0.), (None, "not_filled"))
        sig = replace(sig, path=((102., 105., 99.98, 103.), sig.path[1]))
        fill, _ = fill_price(sig, "level_limit", 0., 0.)
        self.assertEqual(fill, (0, 100., True))
        trade, _ = settle(sig, fill, 1., 2, False, 0., 0.)
        self.assertEqual(trade.closed_at, 2*MINUTE)

    def test_confirmed_retest_waits_for_next_open_and_respects_invalidation(self):
        first = (102., 102.2, 100.05, 100.5)
        sig = setup([first, (100.7, 101., 100.4, 101.)])
        self.assertEqual(fill_price(sig, "confirmed_retest", 0., 0.), ((1, 100.7, False), "filled"))
        bad = replace(sig, path=((102., 102.2, 98.9, 100.5), sig.path[1]))
        self.assertEqual(fill_price(bad, "confirmed_retest", 0., 0.), (None, "stop_before_entry"))

    def test_cost_based_target_keeps_price_when_entry_improves(self):
        sig = setup([(102., 104., 98., 100.), (101., 104., 100., 103.)])
        early, _ = settle(sig, (0, 102., False), "cost", 2, False, 0., 0.)
        cheap, _ = settle(sig, (0, 100., True), "cost", 2, False, 0., 0.)
        self.assertEqual(early.target_quote, cheap.target_quote)
        self.assertLess(cheap.risk_unit, early.risk_unit)
        self.assertEqual(early.closing_reason, "stop")
        self.assertEqual(cheap.closing_reason, "stop")

    def test_shared_directional_risk_is_reserved_until_first_position_closes(self):
        sig_btc = setup([], at=MINUTE)
        sig_eth = setup([], symbol="ETHUSDT", at=2*MINUTE)
        first = Trade(sig_btc.symbol, sig_btc.at, 1, sig_btc.at, 3*MINUTE, 1000., 1100., 900.,
                      100., 100., 100., 100., "target")
        second = replace(first, symbol=sig_eth.symbol, signal_at=sig_eth.at, filled_at=sig_eth.at)
        fills = [(sig_btc, first, "filled"), (sig_eth, second, "filled")]
        cfg = Config("market", 1., 15, False, "all", "all", 1., "direction_cap")
        self.assertEqual(portfolio(fills, cfg)["closed"], 1)
        self.assertEqual(portfolio(fills, replace(cfg, portfolio="shared"))["closed"], 2)

    def test_depth_replay_prices_entry_from_visible_levels_with_risk_limit(self):
        book = Book()
        book.apply(1000, {"type": "snapshot", "data": {"u": 1, "b": [["100", "10"]],
                   "a": [["100.1", ".04"], ["100.14", "10"]]}})
        cfg = Config("market", "cost", 15, False, "all", "all", .5, "single")
        position, reason = enter(Account(cfg), setup([]), book, 1300)
        self.assertEqual(reason, "entered")
        self.assertGreater(position.entry, 100.11)
        self.assertLessEqual(position.planned_risk, .5)
        self.assertLessEqual(position.reserve, 50.)
