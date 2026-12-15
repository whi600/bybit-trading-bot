from contextlib import closing
import unittest

from terminal.execution_study import Book, Leg, Replay, covered, metrics, queue_fill


def depth(update, bids, asks, kind="delta"):
    return {"type": kind, "data": {"u": update, "b": bids, "a": asks}}


class ExecutionStudyTests(unittest.TestCase):
    def test_depth_sweep_and_flow_follow_the_live_book(self):
        book = Book()
        book.apply(1000, depth(1, [["99", "3"]], [["100", "1"], ["101", "4"]], "snapshot"))
        self.assertAlmostEqual(book.sweep(1, 2.), 100.5)
        self.assertIsNone(book.sweep(1, 6.))
        self.assertEqual(book.sweep(-1, 2.), 99.)
        book.apply(1100, depth(2, [["99", "5"]], [["100", "0"]]))
        self.assertEqual(book.ask, 101.)
        self.assertAlmostEqual(book.flow, 3.)
        self.assertFalse(book.fresh(2101))

    def test_limit_fill_needs_matching_prints_and_respects_the_queue(self):
        replay = Replay("ETHUSDT", 0, 100_000, None, [], {}, 300)
        with closing(replay.planner):
            replay.book.apply(1000, depth(1, [["99", "1"]], [["100", "4"]], "snapshot"))
            leg = Leg("limit", 1, 1., 99., 98.9, 101., 98., 105., 10_000)
            replay.order_arrival(1100, leg)
            self.assertTrue(leg.posted)
            self.assertEqual(leg.ahead, 1.)
            self.assertEqual(leg.quantity, 0.)
            replay.public_trade(1150, (1, 99., 4., False))
            replay.public_trade(1200, (-1, 99., 4., True))
            replay.public_trade(1250, (-1, 98.9, 4., False))
            self.assertEqual(leg.quantity, 0.)
            replay.public_trade(1300, (-1, 99., 1.4, False))
            self.assertAlmostEqual(leg.quantity, .4)
            replay.public_trade(1400, (-1, 99., 3., False))
            self.assertAlmostEqual(leg.quantity, 1.)
            self.assertFalse(leg.posted)

    def test_rounding_residue_does_not_open_a_position(self):
        leg = Leg("limit", 1, 1., 99., 98.9, 101., 98., 105., 10_000, ahead=.3)
        self.assertEqual(queue_fill(leg, .1), 0.)
        self.assertEqual(queue_fill(leg, .2), 0.)
        self.assertEqual(leg.ahead, 0.)
        self.assertEqual(queue_fill(leg, .02), .02)

    def test_pending_limit_cancels_when_the_structure_is_invalidated(self):
        replay = Replay("ETHUSDT", 0, 100_000, None, [], {}, 300)
        with closing(replay.planner):
            replay.book.apply(1000, depth(1, [["99", "1"], ["98.4", "2"]], [["100", "4"]], "snapshot"))
            leg = Leg("limit", 1, 1., 99., 98.9, 101., 98., 105., 10_000, boundary=98.5)
            replay.order_arrival(1100, leg)
            self.assertTrue(leg.posted)
            replay.book_update(1200, depth(2, [["99", "0"]], []))
            replay.public_trade(1300, (-1, 99., 5., False))
            self.assertEqual(leg.status, "setup_invalidated")
            self.assertEqual(leg.quantity, 0.)

    def test_signal_denominator_includes_missed_entries_only_when_comparable(self):
        fill = {"quantity": 1., "entry": 101., "exit_price": 102., "net": 1.5,
                "fees": .5, "status": "closed", "requested": 1., "filled_at": 1100}
        missed = {"quantity": 0., "status": "expired_unfilled"}
        rows = [{"at": 1000, "features": {"flow_agrees": True}, "market": fill, "limit": missed},
                {"at": 1000, "features": {"flow_agrees": False}, "market": fill, "limit": fill},
                {"at": 1000, "features": {}, "market": {**fill, "status": "unknown_exit"}, "limit": fill}]
        self.assertFalse(covered(rows[-1]))
        value = metrics(rows, "limit", "none")
        self.assertEqual(value["excluded_data"], 1)
        self.assertEqual(value["comparable_signals"], 2)
        self.assertEqual(value["fills"], 1)
        self.assertEqual(value["net_per_original_signal_usdt"], .75)
        self.assertEqual(metrics(rows, "market", "flow")["net_per_original_signal_usdt"], .75)
