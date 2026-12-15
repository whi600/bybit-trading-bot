from dataclasses import replace
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from terminal.intraday import (BTC, ETH, SPOT_BTC, COST_POLICY, EXIT_BUFFER, HORIZON, MINUTE_MS, Book, Expiry,
                               RECOVERY_LIMIT, TRAILING_POLICY, Check, Entry, ExitPlan, PairFit, PaperLane, Pullback, Sizing,
                               carry_check, pair_check, pullback_check)
from terminal.capital import Lot


def book(at, price, quantity=100):
    return Book(at, ((price - 0.001, quantity),), ((price + 0.001, quantity),))


class IntradayTests(TestCase):
    now = 100 * MINUTE_MS
    lot = Lot(D("0.0001"), D("0.0001"), D("5"), maintenance=D("0.0033"))
    sizing = Sizing(D(50), 10, {BTC: lot, ETH: lot})

    def test_pair_needs_profitable_convergence_within_fifteen_minutes(self):
        books = {key: book(self.now, 100) for key in (BTC, ETH)}
        funding = dict.fromkeys(books, self.now + 2 * HORIZON)
        slow = PairFit(self.now, 1, -0.012, 0.004, 0.99)
        rejected = pair_check(slow, books, funding, self.now, self.sizing)
        self.assertEqual(rejected.reason, "profit_after_15m")
        self.assertGreater(rejected.eta, 15)
        fast = PairFit(self.now, 1, -0.012, 0.004, 0.98)
        accepted = pair_check(fast, books, funding, self.now, self.sizing)
        self.assertEqual(accepted.reason, "eligible")
        self.assertLessEqual(accepted.eta, 15)
        self.assertTrue(0 < accepted.projected < 1)
        self.assertEqual([leg.side for leg in accepted.entry.legs], [-1, 1])
        stronger = pair_check(fast, books, funding, self.now, self.sizing, policy=COST_POLICY)
        self.assertEqual(stronger.reason, "edge_below_cost_multiple")
        self.assertGreater(stronger.required_net, stronger.projected)
        funding[ETH] = self.now + HORIZON
        self.assertEqual(pair_check(fast, books, funding, self.now, self.sizing).reason, "funding_window")

    def test_pullback_requires_projected_net_profit_after_spread_and_fees(self):
        books = {BTC: book(self.now, 100)}
        funding = {BTC: self.now + 2 * HORIZON}
        setup = Pullback(self.now, 1, 100, 0.004)
        samples = [(0.1, 0.2, 0.4)] * 18
        decision = pullback_check(BTC, setup, samples, books, funding, self.now, self.sizing)
        self.assertEqual(decision.eta, 15)
        self.assertIsNotNone(decision.entry)
        self.assertTrue(0 < decision.projected < 1)
        self.assertEqual(pullback_check(BTC, setup, samples, books, funding, self.now, self.sizing,
                                        policy=COST_POLICY).reason, "edge_below_cost_multiple")
        self.assertIsNone(pullback_check(BTC, setup, [(0.1, 0.2, 0.3)] * 18, books, funding, self.now, self.sizing).entry)
        self.assertIsNone(pullback_check(BTC, setup, samples[:5], books, funding, self.now, self.sizing).entry)

    def cost_lane(self, *, invalidation=None):
        check = pullback_check(BTC, Pullback(self.now, 1, 100, 0.004, invalidation), [(3, 3, 3)] * 18,
                               {BTC: book(self.now, 100)}, {BTC: self.now + 2 * HORIZON}, self.now, self.sizing,
                               policy=COST_POLICY)
        lane = PaperLane()
        lane.consider(check, self.now, True)
        self.assertIsNotNone(lane.active)
        return lane

    def tick_cost_lane(self, lane, seconds, price):
        at = self.now + seconds * 1_000
        lane.advance({BTC: book(at, price)}, {}, at)

    def test_cost_target_waits_past_first_profit_and_closes_at_two_costs_net(self):
        lane = self.cost_lane()
        self.tick_cost_lane(lane, 1, 100)
        self.assertIsNotNone(lane.active)
        self.tick_cost_lane(lane, 10, 100.145)
        self.assertIsNotNone(lane.active)
        self.tick_cost_lane(lane, 15, 100.50)
        self.assertEqual(lane.events[-1]["reason"], "cost_target")
        self.assertGreaterEqual(lane.events[-1]["net"], 2 * lane.events[0]["round_trip_cost"])

    def test_trailing_third_admits_small_edge_and_locks_two_thirds_of_the_peak(self):
        books = {BTC: book(self.now, 100)}
        funding = {BTC: self.now + 2 * HORIZON}
        check = pullback_check(BTC, Pullback(self.now, 1, 100, 0.004), [(0.1, 0.2, 0.4)] * 18,
                               books, funding, self.now, self.sizing, policy=TRAILING_POLICY)
        self.assertEqual(check.reason, "eligible")
        self.assertTrue(0 < check.projected < check.entry.exit_plan.target)
        lane = PaperLane()
        lane.consider(check, self.now, True)
        for seconds in (65, 121):
            self.tick_cost_lane(lane, seconds, 100)
            self.assertIsNotNone(lane.active)

        self.tick_cost_lane(lane, 130, 100.23)
        self.assertIsNotNone(lane.active)
        peak = lane.active.peak_net
        self.assertGreater(peak, 0)
        self.tick_cost_lane(lane, 131, 100.21)
        self.assertIsNotNone(lane.active)
        self.tick_cost_lane(lane, 132, 100.18)
        close = lane.events[-1]
        self.assertEqual(close["reason"], "profit_pullback")
        self.assertAlmostEqual(close["peak_net"], peak)
        self.assertAlmostEqual(close["trail_floor"], peak * 2 / 3)
        self.assertTrue(0 < close["net"] < close["trail_floor"])

        lane = PaperLane()
        lane.consider(check, self.now, True)
        self.tick_cost_lane(lane, 2, 99.95)
        self.assertEqual(lane.events[-1]["reason"], "adverse_stop")

        lane = PaperLane()
        lane.consider(check, self.now, True)
        self.tick_cost_lane(lane, 900, 100)
        self.assertEqual(lane.events[-1]["reason"], "time_limit")

    def test_cost_policy_stops_adverse_movement_or_broken_setup_without_waiting(self):
        lane = self.cost_lane()
        self.tick_cost_lane(lane, 2, 99.95)
        self.assertEqual(lane.events[-1]["reason"], "adverse_stop")
        self.assertEqual(lane.events[-1]["duration_ms"], 2_000)
        lane = self.cost_lane(invalidation=99.98)
        self.tick_cost_lane(lane, 3, 99.98)
        self.assertEqual(lane.events[-1]["reason"], "setup_invalidated")
        lane = self.cost_lane()
        self.tick_cost_lane(lane, 3, 100.145)
        self.tick_cost_lane(lane, 4, 100.05)
        self.assertEqual(lane.events[-1]["reason"], "profit_reversed")

    def test_recovery_extension_requires_progress_and_cannot_exceed_two_minutes(self):
        lane = self.cost_lane()
        for seconds in (5, 30, 45, 60):
            self.tick_cost_lane(lane, seconds, 100)
        self.assertEqual(lane.events[-1]["reason"], "no_recovery")
        self.assertEqual(lane.events[-1]["duration_ms"], MINUTE_MS)

        lane = self.cost_lane()
        for seconds, price in ((45, 100), (60, 100.02), (75, 100.04), (90, 100.06), (105, 100.08)):
            self.tick_cost_lane(lane, seconds, price)
            self.assertIsNotNone(lane.active)
        self.tick_cost_lane(lane, 119, 100.10)
        self.assertEqual(lane.events[-1]["reason"], "recovery_timeout")
        self.assertLessEqual(lane.events[-1]["duration_ms"], RECOVERY_LIMIT)

        lane = self.cost_lane()
        lane.advance({}, {}, self.now + RECOVERY_LIMIT)
        self.assertEqual(lane.active.exit_pending, "recovery_timeout")
        self.tick_cost_lane(lane, 123, 100.50)
        self.assertEqual(lane.events[-1]["reason"], "recovery_timeout")
        self.assertEqual(lane.events[-1]["triggered_at"], self.now + RECOVERY_LIMIT)

    def test_pair_stop_skips_same_direction_until_the_spread_resets(self):
        books = {key: book(self.now, 100) for key in (BTC, ETH)}
        legs = self.sizing.position(books, ((BTC, -1, 1), (ETH, 1, 1)))
        plan = ExitPlan(.65, (100, 100))
        entry = Entry((self.now, -1), legs, 3, 2, exit_plan=plan)
        lane = PaperLane()
        lane.consider(Check("eligible", entry), self.now, True)
        now = self.now + 1_000
        lane.advance({BTC: book(now, 100.1), ETH: book(now, 100)}, {}, now)
        self.assertEqual(lane.events[-1]["reason"], "adverse_stop")
        smaller = replace(self.sizing, balance=lane.balance).position(books, ((BTC, -1, 1), (ETH, 1, 1)))
        check = Check("eligible", replace(entry, key=(self.now + MINUTE_MS, -1), legs=smaller))
        lane.consider(check, self.now + MINUTE_MS, True)
        self.assertIsNone(lane.active)
        lane.consider(Check("no_setup"), self.now + MINUTE_MS + 1, True)
        lane.consider(check, self.now + MINUTE_MS + 2, True)
        self.assertIsNotNone(lane.active)

    def test_lane_closes_at_net_profit_or_deadline(self):
        now = self.now
        samples = [(3, 3, 3)] * 18
        lane = PaperLane()
        check = pullback_check(BTC, Pullback(now, 1, 100, 0.004), samples, {BTC: book(now, 100)},
                               {BTC: now + 2 * HORIZON}, now, self.sizing)
        lane.consider(replace(check, entry=replace(check.entry, projected=0)), now, True)
        self.assertIsNone(lane.active)
        lane.consider(check, now, True)
        with patch.object(type(check.entry.legs[0]), "pnl", return_value=0.0):
            lane.advance({BTC: book(now + MINUTE_MS, 100.1)}, {}, now + MINUTE_MS)
        self.assertIsNotNone(lane.active)
        lane.advance({BTC: book(now + 2 * MINUTE_MS, 100.145)}, {}, now + 2 * MINUTE_MS)
        self.assertEqual(lane.events[-1]["reason"], "profit")
        self.assertTrue(0 < lane.events[-1]["net"] < 1)
        self.assertEqual(lane.events[-1]["duration_ms"], 2 * MINUTE_MS)

        lane = PaperLane()
        lane.consider(check, now, True)
        deadline = now + HORIZON
        lane.advance({BTC: book(deadline - EXIT_BUFFER - 1, 99.8)}, {}, deadline - EXIT_BUFFER - 1)
        self.assertIsNotNone(lane.active)
        lane.advance({BTC: book(deadline, 99.8)}, {}, deadline)
        self.assertEqual(lane.events[-1]["reason"], "time_limit")
        self.assertLess(lane.events[-1]["net"], 0)
        self.assertEqual(lane.events[-1]["duration_ms"], HORIZON)

        lane = PaperLane()
        lane.consider(check, now, True)
        lane.advance({}, {}, deadline)
        self.assertEqual(lane.events[-1]["event"], "incomplete")
        self.assertTrue(lane.blocked)

    def test_carry_needs_live_basis_and_expiry_inside_window(self):
        expiry = Expiry("BTCUSDT-TEST", self.now + HORIZON)
        sizing = Sizing(D(50), 10, {SPOT_BTC: self.lot, expiry.key: self.lot})
        books = {SPOT_BTC: book(self.now, 100), expiry.key: book(self.now, 100.5)}
        self.assertEqual(carry_check(expiry, books, self.now - 1, sizing).reason, "expiry_after_15m")
        self.assertEqual(carry_check(expiry, {SPOT_BTC: books[SPOT_BTC], expiry.key: book(self.now, 100.1)},
                                     self.now, sizing).reason, "basis_does_not_cover_costs")
        accepted = carry_check(expiry, books, self.now, sizing)
        self.assertEqual(accepted.reason, "eligible")
        self.assertTrue(0 < accepted.projected < 1)
        lane = PaperLane()
        lane.consider(accepted, self.now, True)
        before = expiry.at - EXIT_BUFFER
        lane.advance({SPOT_BTC: book(before, 101)}, {}, before)
        self.assertIsNotNone(lane.active.spot_exit)
        lane.advance({}, {expiry.symbol: 101}, expiry.at + MINUTE_MS)
        self.assertEqual(lane.events[-1]["reason"], "settlement")
        self.assertEqual(lane.events[-1]["at"], expiry.at)
        self.assertEqual(lane.events[-1]["duration_ms"], HORIZON)

        self.assertEqual(carry_check(expiry, books, self.now, sizing, policy=COST_POLICY).reason, "expiry_after_2m")
        expiry = replace(expiry, at=self.now + RECOVERY_LIMIT)
        lane = PaperLane()
        books[expiry.key] = book(self.now, 105)
        check = carry_check(expiry, books, self.now, sizing, policy=COST_POLICY)
        lane.consider(check, self.now, True)
        self.assertIsNotNone(lane.active)
        midpoint = self.now + MINUTE_MS
        lane.advance({SPOT_BTC: book(midpoint, 100), expiry.key: book(midpoint, 105)}, {}, midpoint)
        self.assertIsNotNone(lane.active)
        before = expiry.at - EXIT_BUFFER
        lane.advance({SPOT_BTC: book(before, 100), expiry.key: book(before, 105)}, {}, before)
        lane.advance({}, {expiry.symbol: 100}, expiry.at)
        self.assertEqual(lane.events[-1]["reason"], "settlement")
        self.assertLessEqual(lane.events[-1]["duration_ms"], RECOVERY_LIMIT)

    def test_hedged_market_lots_budget_and_liquidation(self):
        btc_lot = replace(self.lot, step=D("0.001"), quantity_min=D("0.001"))
        eth_lot = replace(self.lot, step=D("0.01"), quantity_min=D("0.01"))
        sizing = Sizing(D(50), 10, {BTC: btc_lot, ETH: eth_lot})
        books = {BTC: book(self.now, 60_000), ETH: book(self.now, 1_600)}
        pair = sizing.position(books, ((BTC, -1, 1), (ETH, 1, 1)))
        self.assertEqual((pair[0].quantity, pair[1].quantity), (.004, .15))
        self.assertLess(sum(leg.allocated for leg in pair), 50)
        self.assertIsNone(replace(sizing, leverage=1).position(books, ((BTC, -1, 1), (ETH, 1, 1))))
        lane = PaperLane()
        lane.consider(Check("eligible", Entry((0,), pair, 1, .01)), self.now, True)
        after = self.now + 1_000
        lane.advance({BTC: book(after, 66_800), ETH: book(after, 1_600)}, {}, after, {BTC: 66_800})
        self.assertEqual(lane.events[-1]["reason"], "liquidation")
        self.assertLess(lane.balance, D(50))
