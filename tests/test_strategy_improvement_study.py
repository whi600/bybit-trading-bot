from contextlib import closing
import unittest

from terminal.strategy_improvement_study import ExitLeg, ImprovementReplay, MAKER, TAKER, set_cost_filter


def entry_leg(policy):
    leg = ExitLeg("market", 1, 1., 0., 99., 101., 98., 101., 45_000,
                  policy=policy, initial_stop=98., entry_mid=100.)
    leg.fill(1000, 1., 100.)
    return leg


class ImprovementStudyTests(unittest.TestCase):
    def test_maker_target_requires_queue_and_stop_only_closes_the_remainder(self):
        replay = ImprovementReplay(13, None, [], {}, 300)
        with closing(replay.planner):
            replay.book.apply(1000, {"type": "snapshot", "data": {"u": 1, "b": [["100", "4"]], "a": [["101", "2"]]}})
            leg = entry_leg("limit_tp_3r")
            replay.active[id(leg)] = leg
            replay.post_target(1100, leg)
            self.assertTrue(leg.target_posted)
            self.assertEqual(leg.target_ahead, 2.)
            replay.public_trade(1200, (-1, 101., 6., False))
            replay.public_trade(1300, (1, 101., 2.4, False))
            self.assertAlmostEqual(leg.remaining, .6)
            self.assertAlmostEqual(leg.qty_maker, .4)
            replay.book.apply(1400, {"type": "snapshot", "data": {"u": 2, "b": [["98", "4"]], "a": [["98.2", "2"]]}})
            replay.close(1500, leg, "SL")
            s = replay.describe_leg(leg)
            self.assertEqual(s["status"], "closed")
            self.assertEqual(s["maker_exit_qty"], .4)
            self.assertAlmostEqual(s["fees"], 100*TAKER + .4*101*MAKER + .6*98*(1-.0001)*TAKER)
            self.assertEqual(s["fixed_target"], 101.)

    def test_trailing_floor_activates_only_after_costs_and_never_loosens(self):
        replay = ImprovementReplay(13, None, [], {}, 300)
        with closing(replay.planner):
            trade = entry_leg("trail_3r")
            replay.trailing(2000, trade, 100.15)
            self.assertIsNone(trade.trail_activated_at)
            replay.trailing(3000, trade, 100.60)
            self.assertEqual(trade.trail_activated_at, 3000)
            self.assertAlmostEqual(trade.stop, 100.40)
            replay.trailing(4000, trade, 100.50)
            self.assertAlmostEqual(trade.stop, 100.40)
            self.assertEqual(replay.describe_leg(trade)["initial_stop"], 98.)
            self.assertEqual(trade.target, 101.)

    def test_maker_trade_through_target_uses_print_quantity_and_limit_price(self):
        for side in (1, -1):
            with self.subTest(side=side):
                replay = ImprovementReplay(13, None, [], {}, 300)
                with closing(replay.planner):
                    replay.book.apply(1000, {"type": "snapshot", "data": {"u": 1, "b": [["99", "2"]], "a": [["101", "2"]]}})
                    leg = entry_leg("limit_tp_3r")
                    leg.side, leg.target = side, 100.+3*side
                    replay.active[id(leg)] = leg
                    replay.post_target(1100, leg)
                    self.assertTrue(leg.target_posted)
                    self.assertIsNone(leg.target_ahead)
                    replay.public_trade(1200, (side, leg.target, 1., False))
                    replay.public_trade(1300, (side, leg.target+side, 1., True))
                    self.assertEqual(leg.qty_maker, 0.)
                    replay.public_trade(1400, (side, leg.target+side, .4, False))
                    self.assertAlmostEqual(leg.remaining, .6)
                    replay.public_trade(1500, (side, leg.target+side, .8, False))
                    self.assertEqual(leg.result["exit_price"], leg.target)
                    self.assertEqual(leg.result["reason"], "TP_limit")

    def test_cost_filter_uses_only_previously_closed_trades_from_the_same_group(self):
        def row(at, source="s07", label=None):
            return {"at": at, "side": 1, "source": source, "setup": str(at), "cross_agrees": True,
                    "estimated_cost_bps": 13., "market_3r": label or {"status": "marked"}}
        earlier = [row(i, label={"status": "closed", "exit_at": 20, "gross_bps": 20.}) for i in range(12)]
        tied, after, different = row(20), row(21), row(22, "binance")
        set_cost_filter([*earlier, tied, after, different])
        self.assertFalse(tied["cost_filter"]["s07"]["passes"])
        self.assertTrue(after["cost_filter"]["s07"]["passes"])
        self.assertTrue(after["cost_filter"]["s07_and_binance"]["passes"])
        self.assertFalse(different["cost_filter"]["binance"]["passes"])
