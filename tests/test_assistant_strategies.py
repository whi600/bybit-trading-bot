from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from terminal.capital import CapitalSettings
from terminal.ema_chart import EmaChartStrategy
from terminal.engine import Decision, Engine
from terminal.level_hold import PROFILE as LEVEL_HOLD_PROFILE
from terminal.market import MarketFeed
from terminal.runtime import running_terminal
from terminal.sercrypto import RELATIVE_PROFILE, SerCryptoStrategy
from terminal.sercrypto_core import M15, Bar, Context, Instrument, Quote, Rules, Setup, make_plan, rank_relative, relative_strength
from terminal.webapp import TerminalApplication


class AssistantStrategyTests(TestCase):
    def test_sercrypto_widens_daily_screen_without_changing_breakout_identity(self):
        original = Rules.load()
        for ranking, suffix in (("gain", ""), ("relative", "-btc-relative")):
            provider = SerCryptoStrategy(ranking=ranking)
            self.addCleanup(provider.close)
            self.assertEqual(provider.holding_seconds, 90*60)
            self.assertEqual(provider.rules.max_minutes, 90)
            self.assertEqual(provider.rules.min_daily_change, .015)
            self.assertEqual(provider.rules.minimum_net_rr, original.minimum_net_rr)
            self.assertEqual(provider.setup_namespace, original.version+suffix)
            self.assertNotEqual(provider.knowledge_version, provider.setup_namespace)

    def test_relative_selection_is_available_and_restored_with_sercrypto_execution(self):
        with TemporaryDirectory() as folder:
            with running_terminal(folder) as (_, engine):
                self.assertIn(RELATIVE_PROFILE, [card["id"] for card in engine.strategies()["strategies"]])
                self.assertEqual(engine.choose_strategy(RELATIVE_PROFILE)["selected"], RELATIVE_PROFILE)
                self.assertEqual(engine.status()["strategy_profile"], RELATIVE_PROFILE)
                self.assertEqual(engine.settings()["analysis_mode"], "screen")
            with running_terminal(folder) as (_, engine):
                self.assertEqual(engine.strategies()["selected"], RELATIVE_PROFILE)
                self.assertEqual(engine.provider.execution_profile, "sercrypto")
                self.assertEqual(engine.provider.ranking, "relative")

    def test_relative_ranking_uses_closed_contiguous_candles_and_keeps_candidate_limit(self):
        end = 60*M15

        def series(extra):
            close = 100
            bars = []
            for i in range(49):
                close *= 1 + (0.01 if i % 2 else -0.01) + (extra if i >= 45 else 0)
                bars.append(Bar(end-(49-i)*M15, close, close, close, close, 1, 1))
            return bars

        btc, lagging, leading = (series(x) for x in (0, -0.01, 0.01))
        later = Bar(end, 100000, 100000, 100000, 100000, 1, 1)
        self.assertEqual(relative_strength(leading, btc, end), relative_strength(leading+[later], btc, end))
        self.assertIsNone(relative_strength(leading[:9]+leading[10:], btc, end))
        rows = {"BTCUSDT": (btc, []), "LAGUSDT": (lagging, []), "LEADUSDT": (leading, [])}
        contexts = {"LAGUSDT": Context(.14, 9_000_000), "LEADUSDT": Context(.03, 4_000_000)}
        selected, scores = rank_relative(contexts, contexts, rows, end, 1)
        self.assertEqual(selected, ["LEADUSDT"])
        self.assertAlmostEqual(scores["LEADUSDT"], .04)

    def test_catalog_selection_is_persisted_and_cannot_change_during_session(self):
        class ReplayMarket:
            def health(self):
                return {"source": "replay", "fresh": True}

        market = ReplayMarket()
        factories = {"sercrypto": lambda: SerCryptoStrategy(source="replay"),
                     RELATIVE_PROFILE: lambda: SerCryptoStrategy(source="replay", ranking="relative")}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite3"
            engine = Engine(market, path, factories["sercrypto"](), capital=CapitalSettings(), strategy_factories=factories)
            try:
                app = TerminalApplication(market, engine, Path(folder), "replay")
                catalog = app.get("/api/strategies", {})
                self.assertEqual(catalog["selected"], "sercrypto")
                self.assertEqual([card["id"] for card in catalog["strategies"]], ["sercrypto", RELATIVE_PROFILE])
                self.assertIn("+8,91", catalog["strategies"][0]["results"][0])
                with self.assertRaises(ValueError):
                    app.post("/api/strategies/select", {"strategy": "legacy"})
                with self.assertRaises(ValueError):
                    app.post("/api/strategies/select", {"strategy": "price-action"})
                with self.assertRaises(ValueError):
                    app.post("/api/strategies/select", {"strategy": "ema-chart"})
                app.post("/api/strategies/select", {"strategy": RELATIVE_PROFILE})
                session = engine.start_session()
                self.assertEqual(session["ends_at"]-session["started_at"], 4*60*60_000)
                with self.assertRaises(ValueError):
                    app.post("/api/strategies/select", {"strategy": "sercrypto"})
                engine.stop_session()
                self.assertEqual(engine.provider.scan_market(0, Decimal(50), 10)[0], {})
            finally:
                engine.close()
            engine = Engine(market, path, factories["sercrypto"](), capital=CapitalSettings(), strategy_factories=factories)
            try:
                self.assertEqual(engine.status()["strategy_profile"], RELATIVE_PROFILE)
                self.assertEqual(engine.settings()["entry_ttl_seconds"], 90)
            finally:
                engine.close()

    def test_removed_ema_choice_stops_the_old_session_on_upgrade(self):
        class ArchivedMarket:
            def health(self):
                return {"source": "bybit", "fresh": False}

        for explicit_choice in (False, True):
            with self.subTest(explicit_choice=explicit_choice), TemporaryDirectory() as folder:
                path = Path(folder) / "bybit-journal.sqlite3"
                old = Engine(ArchivedMarket(), path, EmaChartStrategy(), capital=CapitalSettings(),
                             strategy_factories={"ema-chart": EmaChartStrategy})
                try:
                    session = old.start_session()
                    if explicit_choice:
                        with old._db:
                            old._db.execute("INSERT INTO assistant_preferences VALUES (1,'ema-chart')")
                finally:
                    old.close()
                with (patch.object(MarketFeed, "start"), patch.object(Engine, "start"),
                      running_terminal(folder, mode="bybit") as (_, current)):
                    self.assertEqual(current.status()["strategy_profile"], LEVEL_HOLD_PROFILE)
                    self.assertEqual(current.session(session["id"])["status"], "STOPPED")
                    self.assertEqual({card["id"] for card in current.strategies()["strategies"]},
                                     {LEVEL_HOLD_PROFILE, "sercrypto", RELATIVE_PROFILE})
                    with self.assertRaises(ValueError):
                        current.choose_strategy("ema-chart")

    def test_sercrypto_uses_first_fresh_net_gain_after_half_hour(self):
        for ranking in ("gain", "relative"):
            with self.subTest(ranking=ranking):
                self._sercrypto_exit(ranking, timed=True)

    def test_original_sercrypto_plan_uses_altcoin_quotes_for_paper_entry_and_exit(self):
        self._sercrypto_exit("gain", timed=False)

    def _sercrypto_exit(self, ranking, timed):
        at = 1_800_000_000_000
        clock = at+1_000
        symbol = "SOLUSDT"

        class Market:
            def health(self):
                return {"source": "bybit", "fresh": False, "status": "reconnecting"}

        provider = SerCryptoStrategy(ranking=ranking)
        spec = Instrument(symbol, 0, 0.01, 0.01, 0.01, 5.0, 10000.0, 50.0, 28_800_000)
        provider._instruments[symbol] = spec
        setup = Setup(symbol, at, at-3_600_000, 112, at-900_000, 103, 99.5, 98.7, 111.99, 100,
                      5.5, 0.2, 0.04, 0.08, 5_000_000)
        quote = {"symbol": symbol, "source": "bybit", "bid": 99.99, "ask": 100.01, "price": 100,
                 "fresh": True, "ts": clock, "exchange_ts": clock, "received_at": clock,
                 "next_funding_at_ms": at+21_600_000, "mark_price": 100, "ask_size": 1_000.0}
        decision = Decision("LONG", "Пробой наклонной", setup_key=setup.key, invalidation_price=setup.line,
                            stop_loss=setup.stop, take_profit=setup.target, knowledge_version=provider.knowledge_version,
                            knowledge_context={"signal_at_ms": at, "setup": asdict(setup)})
        expected, reason = make_plan(setup, Quote(clock, quote["bid"], quote["ask"],
                                                  quote["next_funding_at_ms"], 1000), spec, provider.rules, 50)
        self.assertIsNotNone(expected, reason)
        engine = Engine(Market(), ":memory:", EmaChartStrategy(), capital=CapitalSettings(),
                        clock_ms=lambda: clock, strategy_factories={"ema-chart": EmaChartStrategy,
                                                                    "sercrypto": lambda: provider})
        self.addCleanup(engine.close)
        engine.choose_strategy("sercrypto")
        engine.start_session()
        done = Event()
        with (patch.object(provider, "track"), patch.object(provider, "snapshot", side_effect=lambda _: dict(quote)),
              patch.object(provider, "quotes", side_effect=lambda *args: [dict(quote)]),
              patch.object(provider, "scan_market", return_value=({symbol: (quote, decision)}, "Контракт проверен", False)),
              patch.object(engine._wake, "set", side_effect=done.set)):
            engine.tick()
            self.assertTrue(done.wait(2))
            engine.tick()
            signal, = engine.list_signals(symbol=symbol)
            self.assertEqual(signal["status"], "ACTIVE")
            self.assertEqual(signal["expires_at"], at+90_000)
            self.assertAlmostEqual(signal["quantity"], expected.quantity)
            self.assertAlmostEqual(signal["risk_usdt"], expected.risk)
            self.assertEqual(engine.status()["status"], "RUNNING")
            self.assertEqual(engine.status()["strategy_quotes"][symbol], quote)
            ticket = engine.sercrypto_manual_plan(signal["id"])
            self.assertEqual(ticket["symbol"], symbol)
            self.assertEqual(ticket["quantity"], f"{expected.quantity:.2f}")
            self.assertEqual((ticket["take_profit"], ticket["stop_loss"]), ("111.99", "98.70"))
            self.assertEqual(ticket["holding_minutes"], 90)
            self.assertEqual(engine.list_trades(), [])

            quote["fresh"] = False
            engine.tick()
            self.assertEqual(engine.signal(signal["id"])["status"], "ACTIVE")
            with self.assertRaisesRegex(ValueError, "свежая"):
                engine.sercrypto_manual_plan(signal["id"])
            with self.assertRaises(ValueError):
                engine.confirm_entry(signal["id"])
            quote["fresh"] = True
            clock = at+90_000
            with self.assertRaisesRegex(ValueError, "окно входа|Окно входа"):
                engine.sercrypto_manual_plan(signal["id"])
            clock = at+1000
            trade = engine.confirm_entry(signal["id"])
            with self.assertRaises(ValueError):
                engine.sercrypto_manual_plan(signal["id"])
            self.assertEqual(trade["mode"], "paper")
            self.assertEqual(trade["symbol"], symbol)
            self.assertAlmostEqual(trade["entry_price"], expected.entry)
            self.assertEqual(trade["deadline_at"], clock+90*60_000)
            engine.stop_session()
            with self.assertRaises(ValueError):
                engine.choose_strategy("ema-chart")
            if timed:
                clock += 30*60_000-1
                quote.update(bid=101, ask=101.02, price=101.01, ts=clock, received_at=clock, exchange_ts=clock)
                engine.tick()
                self.assertEqual(engine.list_trades()[0]["status"], "OPEN")
                clock += 1
                quote.update(ts=clock, received_at=clock, exchange_ts=clock)
                engine.tick()
                result, = engine.list_trades()
                self.assertEqual(result["close_reason"], "NET_PROFIT_30M")
                self.assertGreater(result["pnl_net"], 0)
                return
            clock += 2_000
            quote.update(bid=112, ask=112.02, price=112.01, ts=clock, received_at=clock, exchange_ts=clock)
            engine.tick()
            closed, = engine.list_trades(symbol=symbol)
            self.assertEqual(closed["close_reason"], "TP")
            self.assertGreater(closed["pnl_net"], 0)
            self.assertEqual(engine.choose_strategy("ema-chart")["selected"], "ema-chart")
