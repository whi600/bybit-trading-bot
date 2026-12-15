from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from terminal.capital import Lot
from terminal.ema_chart import Bracket, PullbackPath, aggregate_chart, bracket_check, chart_context, forecast_pullback
from terminal.intraday import BTC, COST_POLICY, HORIZON, STEP, Book, PaperLane, Pullback, Sizing
from terminal.live_intraday import choose_pullback
from terminal.price_action import Swing

AT = 20 * 12 * STEP
LOT = Lot(Decimal(".001"), Decimal(".001"), Decimal("5"))
SIZING = Sizing(Decimal("50"), 10, {BTC: LOT})


def book(at, mid):
    return Book(at, ((mid - .005, 100.),), ((mid + .005, 100.),))


class EMAChartTests(TestCase):
    def test_replay_stops_before_rebound_for_both_sides(self):
        for side in (1, -1):
            with self.subTest(side=side):
                bracket = Bracket(side, 100.-side, 100.+2*side, 1., 1.)
                self.assertEqual(bracket.settle([(100., 103., 97., 102.)]), ("stop", 100.-side, 0))
                gap = 100.-3*side
                self.assertEqual(bracket.settle([(gap, 104., 96., 100.)]), ("stop", gap, 0))

    def test_calibration_charges_stop_and_uses_completed_paths_only(self):
        setup = Pullback(AT, 1, 100., .01, 99.)
        books = {BTC: book(AT, 100.)}
        candidate, bracket = bracket_check(BTC, setup, books, {BTC: AT+2*HORIZON}, AT, SIZING)
        loss = PullbackPath(AT, ((0., 2., -2., 1.),) * 3)
        gain_future = PullbackPath(AT+STEP, ((0., 2., 0., 1.),) * 3)
        self.assertEqual(forecast_pullback(candidate, bracket, setup, [loss] * 11 + [gain_future]).reason,
                         "calibration_too_small")
        forecast = forecast_pullback(candidate, bracket, setup, [loss] * 12 + [gain_future] * 100)
        self.assertEqual(forecast.reason, "calibrated_net_nonpositive")
        self.assertLess(forecast.projected, 0.)

    def test_live_mode_uses_bracket_and_logs_evidence(self):
        setup = Pullback(AT, 1, 100., .01, 99.)
        path = PullbackPath(AT-STEP, ((0., 2., 0., 1.),) * 3)
        evidence = {"level": 99., "candle": "rejection_wick", "next_opposing_level": None}
        predictor = SimpleNamespace(ema_mode="chart", setups={BTC: setup},
                                    paths={BTC: {1: [path]*12}}, charts={BTC: ("ok", evidence)})
        check = choose_pullback(predictor, {BTC: book(AT, 100.)}, {BTC: AT+2*HORIZON}, AT, SIZING, policy=COST_POLICY)
        lane = PaperLane()
        lane.consider(check, AT, True)
        self.assertEqual(lane.events[0]["analysis"]["target_first"], 12)
        self.assertEqual(lane.events[0]["analysis"]["level"], 99.)
        next_at = AT+1000
        lane.advance({BTC: book(next_at, 98.9)}, {}, next_at)
        lane.advance({BTC: book(next_at+1000, 103.)}, {}, next_at+1000)
        self.assertEqual([event["event"] for event in lane.events], ["entry", "close"])
        self.assertEqual(lane.events[-1]["reason"], "setup_invalidated")
        self.assertLess(lane.events[-1]["net"], 0.)

    def test_level_must_have_existed_before_the_trigger_candle(self):
        rows = [(at, 100., 101., 100., 100.2) for at in range(0, AT, STEP)]
        rows[-1] = (AT-STEP, 100., 101.3, 98.98, 101.1)
        setup = Pullback(AT, 1, 101.1, .01, 98.98)
        hours = aggregate_chart(rows, AT-STEP)[60]
        self.assertEqual(len(hours), 19)
        extended = [(at, 100., 101., 100., 100.2) for at in range(-12*STEP, 0, STEP)] + rows
        low = Swing(AT-25*STEP, AT-STEP, 99.)
        with patch("terminal.ema_chart.swings", side_effect=[([], [low]), ([], [])]):
            reason, known = chart_context(extended, setup)
        self.assertEqual(reason, "ok")
        self.assertEqual(known["candle"], "rejection_wick")
        with patch("terminal.ema_chart.swings", return_value=([], [])):
            self.assertEqual(chart_context(extended, setup), ("no_reaction_at_known_level", None))
