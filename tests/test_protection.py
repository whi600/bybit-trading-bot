import unittest

from terminal.protection import MINUTE_MS, observe, settings


class ProtectionTest(unittest.TestCase):
    def test_tiny_positive_peak_never_arms_the_exit(self):
        config = settings("combined_patient", -1, 58_805, 40, 13, 58_805, 30)
        state = {}
        observe(config, state, 0, 58_800, -13)
        observe(config, state, MINUTE_MS - 1, 58_734, 0.0048 / 470 * 10_000)
        reason = observe(config, state, MINUTE_MS, 58_747, -0.0977 / 470 * 10_000)
        self.assertIsNone(reason)
        self.assertNotIn("floor_bps", state)

    def test_trailing_profit_is_armed_with_room_and_follows_the_peak(self):
        config = settings("combined_patient", 1, 100, 0.40, 14, 100.4, 28)
        state = {}
        observe(config, state, 0, 100.4, -14)
        observe(config, state, MINUTE_MS - 1, 101, 24)
        self.assertIsNone(observe(config, state, MINUTE_MS, 101, 24))
        self.assertAlmostEqual(state["floor_bps"], 24 * 2 / 3)
        observe(config, state, 2 * MINUTE_MS - 1, 101.4, 31)
        self.assertIsNone(observe(config, state, 2 * MINUTE_MS, 101.4, 30))
        self.assertAlmostEqual(state["floor_bps"], 31 * 2 / 3)
        self.assertEqual(observe(config, state, 2 * MINUTE_MS + 100, 101.1, 19), "BUFFERED_TRAIL")

    def test_reversal_requires_two_consecutive_minutes_and_a_fresh_quote(self):
        for side in [1, -1]:
            with self.subTest(side=side):
                config = settings("combined_patient", side, 100, 1, 14, 100, 30)
                state = {}
                against = 100 - side * 0.10
                observe(config, state, 0, 100, -14)
                observe(config, state, MINUTE_MS - 1, against, -20)
                self.assertIsNone(observe(config, state, MINUTE_MS, against, -20))
                observe(config, state, 2 * MINUTE_MS - 1, against, -20)
                self.assertIsNone(observe(config, state, 2 * MINUTE_MS + 11_000, against, -20))
                observe(config, state, 3 * MINUTE_MS - 1, against, -20)
                self.assertIsNone(observe(config, state, 3 * MINUTE_MS, against, -20))
                observe(config, state, 4 * MINUTE_MS - 1, against, -20)
                self.assertEqual(observe(config, state, 4 * MINUTE_MS, against, -20), "SETUP_FAILED")
