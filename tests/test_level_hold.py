from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from terminal import level_chart, level_hold
from terminal.capital import CapitalSettings, Lot
from terminal.ema_chart import EmaChartStrategy
from terminal.engine import Engine, RiskSettings, encode
from terminal.market import MarketFeed
from terminal.webapp import TerminalApplication


SYMBOL = "HYPEUSDT"
DAY = 1_800_000_000_000//level_hold.DAY_MS*level_hold.DAY_MS


def quote(ts, bid=100.01, ask=100.03, *, sell=None, buy=0.):
    return {"ts": ts, "received_at": ts, "exchange_ts": ts, "symbol": SYMBOL, "source": "bybit",
            "bid": bid, "ask": ask, "price": (bid+ask)/2, "fresh": True, "bid_low": bid, "ask_high": ask,
            "bid_size": 1000., "ask_size": 1000., "highest_buy": buy, "lowest_sell": sell,
            "buy": 20., "sell": 20., "next_funding_at_ms": ts+14_400_000}


def signal_tape(end):
    for i in range(-299, 1):
        bid, ask = (99.99, 100.01) if i <= -10 else (100.01, 100.03)
        row = quote(end+i*1000, bid, ask)
        if -40 < i <= -10:
            row["sell"] = 600.
        yield row


def chart_bars(at, interval):
    step = int(interval)*60_000
    boundary = at//step*step
    length = level_chart.WINDOWS[interval]
    highs = {12: 100.21} if interval == "5" else {5: 103, 14: 102}
    lows = {} if interval == "5" else {7: 98, 18: 97}
    return [{"time": boundary-(length-i)*step, "high": highs.get(i, 100.09), "low": lows.get(i, 99),
             "confirmed": True} for i in range(length)]


class FixtureTape:
    def __init__(self):
        self.history = []
        self.current = None

    def snapshot(self, symbol, now):
        return {**self.current, "ts": now, "received_at": now, "exchange_ts": now}

    def advance(self, now):
        pass

    def quotes(self, symbol, first, until):
        return [q for q in self.history if q["symbol"] == symbol and first <= q["ts"] <= until]


class FixtureMarket:
    level_tape = None

    def __init__(self):
        self.level_tape = FixtureTape()
        self.enabled = False

    def health(self):
        return {"source": "bybit", "fresh": True, "status": "live"}

    def set_level_tape(self, enabled):
        self.enabled = enabled

    def instrument_lot(self, symbol):
        return Lot(Decimal(".01"), Decimal(".01"), Decimal("5"), price_step=Decimal(".01"))

    def candles(self, symbol, interval, limit):
        return chart_bars(self.level_tape.history[-1]["ts"], interval) if self.level_tape.history else []


class LevelHoldTests(TestCase):
    def test_chart_context_only_uses_contiguous_closed_candles_before_signal(self):
        at = DAY+3_600_000-1
        candles = {tf: chart_bars(at, tf) for tf in level_chart.WINDOWS}
        context = level_chart.assess_chart(candles, at, 1, 100.01, 99.36, 102.2)
        self.assertEqual(context["trend_15m"], -1)
        self.assertTrue(context["against_trend"])
        self.assertEqual((context["level_interval"], context["level"]), ("5", 100.21))
        self.assertTrue(context["level_before_target"])
        self.assertTrue(context["level_within_stop_distance"])
        candles["5"].append({**candles["5"][-1], "time": at//300_000*300_000,
                             "high": 100.02, "low": 99.5})
        self.assertEqual(level_chart.assess_chart(candles, at, 1, 100.01, 99.36, 102.2), context)
        candles["5"][-2]["confirmed"] = False
        partial = level_chart.assess_chart(candles, at, 1, 100.01, 99.36, 102.2)
        self.assertEqual(partial["intervals"], ["15"])
        self.assertEqual(partial["level"], 102)

    def test_tape_reconnect_keeps_completed_seconds_and_leaves_a_gap(self):
        tape = level_hold.LevelTape()
        tape.enable(True)

        def book(at, bid):
            tape.ingest({"topic": f"orderbook.1.{SYMBOL}", "type": "snapshot", "ts": at,
                         "data": {"b": [[bid, "10"]], "a": [["25.01", "12"]]}}, at)

        book(DAY+100, "24.99")
        tape.advance(DAY+1000)
        book(DAY+1100, "25")
        tape.reset_streams()
        self.assertFalse(tape.snapshot(SYMBOL, DAY+1200)["fresh"])
        tape.advance(DAY+5000)
        book(DAY+5100, "25")
        tape.advance(DAY+6000)
        rows = tape.quotes(SYMBOL, DAY, DAY+6000)
        self.assertEqual([(row["ts"], row["bid"]) for row in rows], [(DAY+999, 24.99), (DAY+5999, 25)])
        tape.enable(False)
        self.assertFalse(tape.quotes(SYMBOL, DAY, DAY+6000))

    def test_market_fill_splits_stop_extremes_in_the_opening_second(self):
        tape = level_hold.LevelTape()
        tape.enable(True)

        def book(offset, bid):
            tape.ingest({"topic": f"orderbook.1.{SYMBOL}", "type": "snapshot", "ts": DAY+offset,
                         "data": {"b": [[bid, "5"]], "a": [["100.03", "5"]]}}, DAY+offset)

        book(100, "99.85")
        book(200, "100.01")
        self.assertEqual(tape.snapshot_for_entry(SYMBOL, DAY+300)["bid_low"], 99.85)
        book(400, "99.95")
        book(500, "100.01")
        tape.advance(DAY+1000)
        tape.advance(DAY+2000)
        first, second = tape.quotes(SYMBOL, DAY, DAY+2000)
        self.assertEqual(first["bid_low"], 99.85)
        self.assertEqual(first["after_entry"]["bid_low"], 99.95)
        self.assertNotIn("after_entry", second)

    def test_detector_prices_only_from_completed_history_and_requires_coverage(self):
        at = DAY+3_600_000-1
        rows = list(signal_tape(at))
        idea = level_hold.detect(rows, at)
        self.assertEqual(idea["direction"], 1)
        self.assertEqual(idea["level"], 99.99)
        self.assertIsNone(level_hold.detect(rows[:-1], at))
        self.assertIsNone(level_hold.detect(rows[:-30]+rows[-10:], at))
        self.assertEqual(level_hold.detect(rows+[quote(at+1000, 5, 6)], at), idea)

    def test_market_rechecks_freshness_price_and_prior_stop_before_fill(self):
        clock = DAY+3_600_000
        market = FixtureMarket()
        engine = Engine(market, ":memory:", level_hold.LevelHoldStrategy(), capital=CapitalSettings(),
                        clock_ms=lambda: clock, strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy})
        self.addCleanup(engine.close)
        engine.start_session()
        market.level_tape.history = list(signal_tape(clock-1))
        market.level_tape.current = quote(clock)
        engine.tick()
        signal, = engine.list_signals()
        market.level_tape.current["fresh"] = False
        with self.assertRaisesRegex(ValueError, "свежую котировку"):
            engine.confirm_entry(signal["id"])
        market.level_tape.current = quote(clock, bid=100.50, ask=100.52)
        with self.assertRaisesRegex(ValueError, "Цена ушла"):
            engine.confirm_entry(signal["id"])
        self.assertIsNone(engine.signal(signal["id"]).get("limit_state"))
        market.level_tape.current = quote(clock)
        with self.assertRaisesRegex(ValueError, "рыночного входа"):
            engine.confirm_entry(signal["id"], 100)
        market.level_tape.current = quote(clock, bid=100, ask=100.10)
        with self.assertRaisesRegex(ValueError, "Спред"):
            engine.confirm_entry(signal["id"])
        market.level_tape.current = {**quote(clock), "next_funding_at_ms": clock+60_000}
        with self.assertRaisesRegex(ValueError, "Фандинг"):
            engine.confirm_entry(signal["id"])
        market.level_tape.current = quote(clock)
        market.level_tape.history.append({**quote(clock+14_999), "bid_low": signal["stop_loss"]})
        clock += 15_000
        with self.assertRaisesRegex(ValueError, "дошла до стопа"):
            engine.confirm_entry(signal["id"])
        self.assertFalse(engine.signal(signal["id"])["user_confirmed"])
        self.assertFalse(engine.list_trades())
        self.assertFalse(engine.paper.orders())

    def test_stop_touch_uses_executable_side_for_short(self):
        stop = Decimal("100.05")
        book = quote(DAY, bid=100.01, ask=100.03)
        self.assertFalse(level_hold.stop_touched(book, stop, -1))
        self.assertTrue(level_hold.stop_touched({**book, "ask_high": 100.05}, stop, -1))

    def test_market_confirm_opens_once_at_current_ask_and_keeps_maker_target(self):
        clock = DAY+3_600_000
        market = FixtureMarket()
        factories = {"ema-chart": EmaChartStrategy, level_hold.PROFILE: level_hold.LevelHoldStrategy}
        engine = Engine(market, ":memory:", EmaChartStrategy(), capital=CapitalSettings(),
                        clock_ms=lambda: clock, strategy_factories=factories)
        self.addCleanup(engine.close)
        app = TerminalApplication(market, engine, Path("."), "bybit")
        self.assertEqual(app.post("/api/strategies/select", {"strategy": level_hold.PROFILE})["selected"],
                         level_hold.PROFILE)
        self.assertTrue(market.enabled)
        session = engine.start_session()
        market.level_tape.history = list(signal_tape(clock-1))
        market.level_tape.current = quote(clock)
        engine.tick()
        signal, = engine.list_signals(session["id"])
        self.assertEqual(signal["action"], "LONG")
        self.assertTrue(signal["chart_context"]["against_trend"])
        self.assertEqual(signal["chart_context"]["level"], 100.21)
        self.assertEqual(signal["entry_kind"], "MARKET")
        self.assertNotIn("entry_ready_at", signal)
        self.assertAlmostEqual(signal["entry_low"], 100.03*1.0001)
        self.assertNotIn("Лимит", signal["copy_values"]["plan"])
        self.assertEqual(engine.settings()["entry_kind"], "MARKET")
        self.assertIsNone(engine.settings()["limit_ttl_seconds"])
        self.assertEqual(engine.settings()["entry_ttl_seconds"], 55)
        # Reprice at click time, without waiting for a tick or a trade-through.
        clock += 3275
        market.level_tape.current = {**quote(clock, 100.05, 100.07), "ask_size": .45}
        path = f"/api/signals/{signal['id']}/confirm"
        trade = app.post(path, {})
        self.assertEqual((trade["status"], trade["entry_kind"], trade["opened_at"]), ("OPEN", "MARKET", clock))
        self.assertEqual(app.post(path, {})["id"], trade["id"])
        self.assertEqual(len(engine.list_trades()), 1)
        self.assertFalse(engine.paper.orders())
        posted, = app.get("/api/signals", {"confirmed": ["1"], "limit": ["1"]})["items"]
        self.assertEqual((posted["id"], posted["status"], posted["confirmed_at"]), (signal["id"], "CONFIRMED", clock))
        self.assertNotIn("limit_state", posted)
        self.assertTrue(posted["user_confirmed"])
        self.assertAlmostEqual(trade["entry_price"], 100.07*1.0001)
        self.assertEqual(trade["quantity"], .45)
        self.assertEqual(trade["entry_price"], posted["entry_low"])
        self.assertEqual(trade["stop_loss"], posted["stop_loss"])
        self.assertEqual(trade["take_profit"], posted["take_profit"])
        self.assertAlmostEqual(trade["slippage_cost"], .45*100.07*.0001)
        self.assertAlmostEqual(trade["spread_cost"], .45*.01)
        self.assertAlmostEqual(trade["fees"], trade["notional"]*.00055)
        self.assertAlmostEqual(trade["fees"], posted["cost_preview"]["entry_fee_usdt"])
        self.assertAlmostEqual(posted["cost_preview"]["loss_at_stop_usdt"], trade["risk_usdt"])
        self.assertLessEqual(trade["risk_usdt"], .50)
        self.assertAlmostEqual(engine.capital_view()["available_usdt"], 50-posted["reserved_usdt"])
        self.assertEqual(trade["deadline_at"]-trade["opened_at"], 90*60_000)
        with self.assertRaisesRegex(ValueError, "Дождитесь закрытия"):
            engine.paper.place("BTCUSDT", "LONG", "MARKET", 50, 10)
        # Opening second totals may include extremes reached before the click.
        market.level_tape.history.append({**quote(clock+724), "bid_low": 95})
        clock += 725
        engine.tick()
        self.assertEqual(engine.list_trades()[0]["status"], "OPEN")
        target = trade["take_profit"]
        clock += 1000
        market.level_tape.history.append(quote(clock-1, target-.01, target, buy=target))
        engine.tick()
        self.assertEqual(engine.list_trades()[0]["status"], "OPEN")
        clock += 1000
        market.level_tape.history.append(quote(clock-1, target+.01, target+.02, buy=target+.02))
        engine.tick()
        closed, = engine.list_trades()
        self.assertEqual(closed["close_reason"], "TP")
        self.assertEqual(closed["exit_price"], target)
        self.assertAlmostEqual(closed["fees"], trade["fees"]+target*closed["quantity"]*.0002)
        self.assertEqual(app.post(path, {})["status"], "CLOSED")
        self.assertEqual(len(engine.list_trades()), 1)
        self.assertGreaterEqual(closed["pnl_net"], 3*trade["risk_usdt"]-1e-10)
        self.assertAlmostEqual(closed["pnl_net"], posted["cost_preview"]["net_at_target_usdt"])
        self.assertAlmostEqual(engine.capital_view()["current_balance_usdt"], 50+closed["pnl_net"])
        self.assertEqual(engine.capital_view()["reserved_usdt"], 0)

    def test_three_hour_session_accepts_a_fill_before_cutoff_and_keeps_managing_the_position(self):
        clock = DAY+3_600_000
        market = FixtureMarket()
        engine = Engine(market, ":memory:", level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                        strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy}, capital=CapitalSettings())
        self.addCleanup(engine.close)
        session = engine.start_session()
        end = session["ends_at"]
        self.assertEqual(end-clock, 3*3_600_000)
        clock = end-40_000
        market.level_tape.history = list(signal_tape(clock-1))
        market.level_tape.current = quote(clock)
        engine.tick()
        signal, = engine.list_signals()
        self.assertEqual(signal["expires_at"], end)
        clock = end-1
        limit = engine.confirm_entry(signal["id"])["entry_price"]
        clock = end
        engine.tick()
        self.assertEqual(engine.session(session["id"])["status"], "STOPPED")
        trade, = engine.list_trades()
        self.assertEqual((trade["status"], trade["opened_at"]), ("OPEN", end-1))
        self.assertEqual(trade["deadline_at"]-trade["opened_at"], 90*60_000)

        clock = trade["deadline_at"]
        market.level_tape.history.append(quote(clock, limit, limit+.02))
        engine.tick()
        closed, = engine.list_trades()
        self.assertEqual(closed["close_reason"], "TIME")
        self.assertEqual(engine.session(session["id"])["status"], "STOPPED")

    def test_unconfirmed_signal_expires_without_a_trade_or_reserve(self):
        clock = DAY+3_600_000
        market = FixtureMarket()
        engine = Engine(market, ":memory:", level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                        strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy}, capital=CapitalSettings())
        self.addCleanup(engine.close)
        engine.start_session()
        market.level_tape.history = list(signal_tape(clock-1))
        market.level_tape.current = quote(clock)
        engine.tick()
        signal, = engine.list_signals()
        clock = signal["expires_at"]
        engine.tick()
        with self.assertRaisesRegex(ValueError, "недействителен"):
            engine.confirm_entry(signal["id"])
        expired = engine.signal(signal["id"])
        self.assertEqual(expired["status"], "EXPIRED")
        self.assertFalse(expired["user_confirmed"])
        self.assertEqual(engine.list_trades(), [])
        self.assertEqual(engine.capital_view()["reserved_usdt"], 0)

    def test_short_market_entry_uses_bid_and_charges_taker_on_stop(self):
        from unittest.mock import patch
        clock = DAY+3_600_000
        market = FixtureMarket()
        engine = Engine(market, ":memory:", level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                        strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy}, capital=CapitalSettings())
        self.addCleanup(engine.close)
        engine.start_session()
        market.level_tape.history = list(signal_tape(clock-1))
        market.level_tape.current = quote(clock)
        idea = level_hold.detect(market.level_tape.history, clock-1)
        with patch.object(level_hold, "detect", return_value={**idea, "direction": -1}):
            engine.tick()
        signal, = engine.list_signals()
        market.level_tape.current = {**quote(clock), "bid_size": .42}
        trade = engine.confirm_entry(signal["id"])
        self.assertEqual(trade["action"], "SHORT")
        self.assertEqual(trade["quantity"], .42)
        self.assertAlmostEqual(trade["entry_price"], 100.01*.9999)
        self.assertAlmostEqual(trade["fees"], trade["notional"]*.00055)
        self.assertGreaterEqual(trade["reward_risk"], 3)
        stop = trade["stop_loss"]
        clock += 2000
        market.level_tape.history.append(quote(clock-1, stop-.02, stop))
        engine.tick()
        closed, = engine.list_trades()
        self.assertEqual(closed["close_reason"], "SL")
        self.assertAlmostEqual(closed["pnl_net"], -trade["risk_usdt"])

    def test_profit_exit_after_30_minutes_requires_a_fresh_net_gain(self):
        examples = (
            ("LONG", (100.04, 100.06), (100.16, 100.18), 99.30, 102.0),
            ("SHORT", (99.94, 99.96), (99.82, 99.84), 100.70, 98.0),
        )
        for action, small_gain, profit, stop, target in examples:
            with self.subTest(action=action):
                clock = DAY+3_600_000
                market = FixtureMarket()
                engine = Engine(market, ":memory:", level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                                strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy},
                                capital=CapitalSettings())
                self.addCleanup(engine.close)
                session = engine.start_session()
                opened_at = clock
                market.level_tape.current = quote(opened_at)
                with engine._db:
                    engine._open_trade("trade", session["id"], SYMBOL, action, opened_at, Decimal("100"),
                                       Decimal("0.5"), 10, stop, target, quote(opened_at, 99.99, 100.01),
                                       signal_context={"execution_profile": level_hold.PROFILE, "price_step": .01,
                                                       "level_deadline": opened_at+90*60_000})
                minute_30 = opened_at+30*60_000
                for at, prices, observed_at in (
                    (minute_30-1, profit, minute_30-1),
                    (minute_30, small_gain, minute_30),
                    (minute_30+100, profit, minute_30+11_000),
                ):
                    market.level_tape.history.append(quote(at, *prices))
                    clock = observed_at
                    engine.tick()
                    self.assertEqual(engine.list_trades()[0]["status"], "OPEN")
                    self.assertEqual(engine.closed_trade_events(0), [])
                clock += 1000
                market.level_tape.history.append(quote(clock, *profit))
                engine.tick()
                engine.tick()
                closed, = engine.list_trades()
                self.assertEqual(closed["close_reason"], "NET_PROFIT_30M")
                self.assertEqual(closed["closed_at"], clock)
                self.assertGreater(closed["pnl_net"], 0)
                self.assertEqual(len(engine.closed_trade_events(0)), 1)

    def test_market_confirmation_is_atomic_and_survives_restart(self):
        from unittest.mock import patch
        clock = DAY+3_600_000
        market = FixtureMarket()
        with TemporaryDirectory() as folder:
            path = Path(folder)/"journal.sqlite3"

            def open_engine():
                return Engine(market, path, level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                              strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy},
                              capital=CapitalSettings())

            engine = open_engine()
            try:
                session = engine.start_session()
                market.level_tape.history = list(signal_tape(clock-1))
                market.level_tape.current = quote(clock)
                engine.tick()
                signal, = engine.list_signals()
                with patch.object(engine, "_open_trade", side_effect=ValueError("test rollback")):
                    with self.assertRaisesRegex(ValueError, "test rollback"):
                        engine.confirm_entry(signal["id"])
                self.assertEqual(engine.signal(signal["id"]), signal)
                self.assertEqual(engine.list_trades(), [])
                opened = engine.confirm_entry(signal["id"])
                available = engine.paper.available()
            finally:
                engine.close()
            clock += 91_000
            engine = open_engine()
            try:
                engine.tick()
                self.assertEqual(engine.status()["session"]["id"], session["id"])
                self.assertEqual(engine.confirm_entry(signal["id"])["id"], opened["id"])
                self.assertEqual(len(engine.open_trades()), 1)
                self.assertEqual(engine.paper.available(), available)
                self.assertEqual(engine.signal(signal["id"])["status"], "CONFIRMED")
            finally:
                engine.close()

    def test_daily_cap_survives_restart_and_resets_at_utc_midnight(self):
        clock = DAY+3_600_000
        market = FixtureMarket()
        factories = {level_hold.PROFILE: level_hold.LevelHoldStrategy}
        with TemporaryDirectory() as folder:
            path = Path(folder)/"journal.sqlite3"
            for attempt in range(2):
                engine = Engine(market, path, level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                                strategy_factories=factories, capital=CapitalSettings())
                try:
                    if attempt == 0:
                        session = engine.start_session()
                        for i in range(10):
                            engine._db.execute("INSERT INTO trades(id,session_id,symbol,action,status,opened_at,closed_at,details)"
                                               " VALUES(?,?,?,?,?,?,?,?)", (str(i), session["id"], SYMBOL, "LONG",
                                                                             "CLOSED", clock-500, clock-200,
                                                                             encode({"source":"bybit", "pnl_net":0.,
                                                                                     "execution_profile":level_hold.PROFILE,
                                                                                     "entry_price":100., "notional":20.})))
                        engine._db.commit()
                    self.assertEqual(engine._level_daily_progress(clock), (10, 10))
                    with self.assertRaisesRegex(ValueError, "Закрыто 10 сделок"):
                        engine._check_level_limits(engine._active_session(), clock)
                    self.assertEqual(engine._level_daily_progress(DAY+level_hold.DAY_MS), (0, 10))
                finally:
                    engine.close()

    def test_two_extra_trades_depend_on_first_ten_net_result(self):
        clock = DAY+3_600_000
        engine = Engine(FixtureMarket(), ":memory:", level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                        strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy}, capital=CapitalSettings())
        self.addCleanup(engine.close)
        sid = engine.start_session()["id"]

        def closed(i, pnl):
            engine._db.execute("INSERT INTO trades(id,session_id,symbol,action,status,opened_at,closed_at,details)"
                               " VALUES(?,?,?,?,?,?,?,?)", (str(i), sid, SYMBOL, "LONG", "CLOSED", clock-500, clock-200+i,
                                                            encode({"source":"bybit", "pnl_net":pnl,
                                                                    "execution_profile":level_hold.PROFILE})))

        with engine._db:
            for i in range(10):
                closed(i, .05)
            self.assertEqual(engine._level_daily_progress(clock), (10, 10))
            engine._db.execute("UPDATE trades SET details=json_set(details,'$.pnl_net',.06) WHERE id='0'")
            self.assertEqual(engine._level_daily_progress(clock), (10, 12))
            closed(10, -.5)
            self.assertEqual(engine._check_level_limits({"id":sid}, clock), (11, 12))
            closed(11, -.5)
            with self.assertRaisesRegex(ValueError, "Закрыто 12 сделок"):
                engine._check_level_limits({"id":sid}, clock)

    def test_bybit_stream_uses_complete_seconds_and_excludes_rpi(self):
        market = MarketFeed("bybit")
        market.level_tape.enable(True)
        at = DAY+100
        market._apply_bybit({"topic": f"orderbook.1.{SYMBOL}", "type": "snapshot", "ts": at,
                             "data": {"s": SYMBOL, "b": [["25", "10"]], "a": [["25.01", "12"]]}}, at)
        market._apply_bybit({"topic": f"publicTrade.{SYMBOL}", "ts": at,
                             "data": [{"s": SYMBOL, "p": "25", "v": "2", "S": "Sell", "i": "x", "T": at},
                                      {"s": SYMBOL, "p": "24", "v": "5", "S": "Sell", "i": "y", "T": at, "RPI": True}]}, at+10)
        market._apply_bybit({"topic": f"publicTrade.{SYMBOL}", "ts": at+20,
                             "data": [{"s": SYMBOL, "p": "25", "v": "2", "S": "Sell", "i": "x", "T": at},
                                      {"s": SYMBOL, "p": "24", "v": "50", "S": "Sell", "i": "z", "T": at-1000}]}, at+20)
        self.assertEqual(market.level_tape.quotes(SYMBOL, DAY, DAY+1000), [])
        market.level_tape.advance(DAY+1000)
        row, = market.level_tape.quotes(SYMBOL, DAY, DAY+1000)
        self.assertEqual((row["ts"], row["sell"], row["lowest_sell"]), (DAY+999, 50., 25.))

    def test_daily_loss_limit_applies_to_level_hold_and_sercrypto(self):
        clock = DAY + 3_600_000
        engine = Engine(FixtureMarket(), ":memory:", level_hold.LevelHoldStrategy(), clock_ms=lambda: clock,
                        strategy_factories={level_hold.PROFILE: level_hold.LevelHoldStrategy},
                        risk=RiskSettings(max_daily_loss=Decimal(".01")), capital=CapitalSettings())
        self.addCleanup(engine.close)
        session = engine.start_session()
        with engine._db:
            engine._db.execute("INSERT INTO trades(id,session_id,symbol,action,status,opened_at,closed_at,details) "
                               "VALUES(?,?,?,?,?,?,?,?)", ("loss", session["id"], SYMBOL, "LONG", "CLOSED", clock-500,
                                                            clock-200, encode({"source":"bybit", "pnl_net":-.1})))
        with self.assertRaisesRegex(ValueError, "Достигнут дневной лимит"):
            engine._check_level_limits(session, clock)
        with self.assertRaisesRegex(ValueError, "Достигнут дневной лимит"):
            engine._check_limits(session["id"], clock, sercrypto=True)


class LevelHoldShadowTests(TestCase):
    @staticmethod
    def scenario(at, *, pressure=False, rebound=False):
        rows = list(signal_tape(at))
        for row in rows:
            age = (at - row["ts"]) // 1000
            if pressure and 10 <= age < 40:
                row.update(buy=115., sell=220.)
            if rebound and age < 10:
                row.update(quote(row["ts"], bid=100.003, ask=100.023))
        return rows

    def test_adjacent_detector_only_relaxes_one_filter(self):
        at = DAY + 3_600_000 - 1
        base = self.scenario(at)
        strict = level_hold.detect(base, at)
        shadow = level_hold.detect_shadow(base, at)
        self.assertEqual(shadow["family"], "base")
        self.assertEqual({key: shadow[key] for key in strict}, strict)
        for family in ("pressure", "rebound"):
            with self.subTest(family=family):
                rows = self.scenario(at, **{family: True})
                self.assertIsNone(level_hold.detect(rows, at))
                self.assertEqual(level_hold.detect_shadow(rows, at)["family"], family)
        self.assertIsNone(level_hold.detect_shadow(self.scenario(at, pressure=True, rebound=True), at))

    def setUp(self):
        from contextlib import closing
        import sqlite3
        from terminal.level_shadow import ShadowJournal

        path = Path(self.enterContext(TemporaryDirectory())) / "shadow.sqlite3"
        self.connect = lambda: self.enterContext(closing(sqlite3.connect(path)))
        self.market = FixtureMarket()
        self.journal = ShadowJournal(self.connect(), self.market)
        self.start = DAY + 3_600_000
        self.tape = self.market.level_tape
        self.tape.history = self.scenario(self.start - 1, pressure=True)
        self.tape.current = quote(self.start)
        self.journal.tick(self.start)

    def assert_case(self, state, reason=None):
        row, = self.journal.db.execute("SELECT * FROM cases")
        self.assertEqual((row["state"], row["reason"], row["family"]), (state, reason, "pressure"))
        return row

    def post_and_fill(self):
        start = self.start
        wait = self.assert_case("WAITING")
        self.assertIsNone(wait["pnl_net"])
        self.tape.history.extend(quote(start + i * 1000 + 999) for i in range(30))
        self.journal.tick(start + 30_000)
        self.assert_case("RESTING")
        # A touch on the bid alone cannot fill the virtual buy limit.
        self.tape.history.append(quote(start + 31_999, 99.99, 100.01))
        self.journal.tick(start + 32_000)
        self.assert_case("RESTING")
        self.tape.history.append(quote(start + 32_999, 99.99, 100.01, sell=99.99))
        self.journal.tick(start + 33_000)
        self.assertIsNone(self.assert_case("OPEN")["pnl_net"])

    def test_persistent_stop_label_includes_fees_and_stress(self):
        import json
        from terminal.level_shadow import ShadowJournal

        self.post_and_fill()
        self.journal = ShadowJournal(self.connect(), self.market)
        self.tape.history.append(quote(self.start + 33_999, 99.20, 99.22))
        self.journal.tick(self.start + 34_000)
        row = self.assert_case("CLOSED", "SL")
        self.assertEqual(row["closed_at"], self.start + 33_999)
        self.assertEqual(row["resolved_at"], self.start + 34_000)
        details = json.loads(row["details"])
        entry, size = (Decimal(details["plan"][key]) for key in ("entry", "size"))
        for key, slip in (("pnl_net", Decimal(".0001")), ("stress_net", Decimal(".0003"))):
            fill = Decimal("99.2") * (1 - slip)
            net = size * (fill - entry - entry * level_hold.MAKER - fill * level_hold.TAKER)
            self.assertAlmostEqual(row[key], float(net))

    def test_a_missing_second_while_open_does_not_create_a_label(self):
        self.post_and_fill()
        self.tape.history.append(quote(self.start + 34_999, 99.20, 99.22))
        self.journal.tick(self.start + 35_000)
        row = self.assert_case("SKIPPED", "TAPE_GAP_AT_EXIT")
        self.assertIsNone(row["closed_at"])
        self.assertIsNone(row["pnl_net"])
        self.assertIsNone(row["stress_net"])

    def test_brief_gap_far_from_an_exit_is_recorded_with_the_case(self):
        import json

        self.post_and_fill()
        self.journal.tick(self.start + 34_000)
        self.assert_case("OPEN")
        self.tape.history.append(quote(self.start + 34_999))
        self.journal.tick(self.start + 35_000)
        row = self.assert_case("OPEN")
        self.assertEqual(json.loads(row["details"])["missing_while_open_seconds"], 1)

        self.tape.history.append(quote(self.start + 35_999, 99.20, 99.22))
        self.journal.tick(self.start + 36_000)
        row = self.assert_case("CLOSED", "SL")
        self.assertEqual(json.loads(row["details"])["missing_while_open_seconds"], 1)
