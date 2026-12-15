from types import SimpleNamespace
from unittest import TestCase

from terminal.ema_market_context_study import clock_context, level_reaction
from terminal.price_action_history import DAY, MINUTE, utc


class EMAMarketContextStudyTests(TestCase):
    def test_volume_reference_uses_prior_matching_hours_without_signal_candle(self):
        target = utc("2026-11-04") + 12 * 60 * MINUTE

        def bar(at, size):
            return {"time": at, "volume": size, "high": 102., "low": 98., "close": 100.}

        earlier = [bar(target - day*DAY + i*5*MINUTE, 10.) for day in (5, 2, 1) for i in range(12)]
        weekend = [bar(target - 4*DAY + i*5*MINUTE, 1000.) for i in range(12)]
        data = sorted(earlier+weekend+[bar(target, 25.), bar(target+5*MINUTE, 10000.)], key=lambda row: row["time"])
        result = clock_context(data, {target+5*MINUTE})[target+5*MINUTE]
        self.assertEqual(result["reference_candles"], 36)
        self.assertEqual(result["clock_volume"], 2.5)
        self.assertEqual(result["clock_range"], 1.)

    def test_touch_requires_two_closes_inside_confirmation_and_ignores_next_minute(self):
        for side in (-1, 1):
            with self.subTest(side=side):
                at = 9*MINUTE
                signal = SimpleNamespace(at=at, side=side, level=100., tolerance=.4)
                bars = {}
                for k in range(5):
                    adverse = 100 + side*(-.1 if k == 1 else .4)
                    value = 100 + side*.6
                    bars[at-(5-k)*MINUTE] = {"high": max(value, adverse), "low": min(value, adverse), "close": value}
                bars[at] = {"high": 105., "low": 95., "close": 100.}
                result = level_reaction(signal, bars)
                self.assertTrue(result["closed_above_level_in_trade_direction_twice"])
                self.assertTrue(result["crossed_exact_level"])
                self.assertEqual(result["last_touch_minute"], 2)
                bars[at-MINUTE] = {"high": 101., "low": 99., "close": 100.+side*.4}
                self.assertFalse(level_reaction(signal, bars)["closed_above_level_in_trade_direction_twice"])
