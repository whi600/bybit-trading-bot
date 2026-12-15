import json
import os
import tempfile
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from terminal.runtime import PROJECT, RuntimeInUse, running_terminal


class RuntimeTests(unittest.TestCase):
    def test_journal_lock_is_shared_between_frontends_and_released_at_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            with running_terminal(directory):
                with self.assertRaises(RuntimeInUse), running_terminal(directory):
                    self.fail("A second engine acquired the same journal")
            with running_terminal(directory) as (_, engine):
                self.assertEqual(engine.status()["status"], "IDLE")


@unittest.skipUnless(find_spec("PySide6"), "PySide6 is optional for the HTTP app")
class DesktopTests(unittest.TestCase):
    def test_sercrypto_guide_opens_exact_contract_and_clears_expired_order_values(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QDesktopServices, QIcon
        from PySide6.QtWidgets import QApplication
        from terminal.desktop import AssistantWindow
        from terminal.sercrypto import RELATIVE_PROFILE

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory, running_terminal(directory) as (market, engine):
            window = AssistantWindow(market, engine, QIcon())
            window.show()
            try:
                self.assertFalse(window.bybit_guide.isVisible())
                window.strategy_choice.setCurrentIndex(window.strategy_choice.findData(RELATIVE_PROFILE))
                self.assertTrue(window.bybit_guide.isVisible())
                window.strategy_apply.click()
                self.assertEqual(window.active_strategy, RELATIVE_PROFILE)
                window.bybit_guide.click()
                guide = window.sercrypto_guide
                self.assertFalse(guide.open_contract.isEnabled())
                plan = {"symbol": "1000PEPEUSDT", "quantity": "120", "take_profit": "0.007150", "stop_loss": "0.006740",
                        "entry_low": .0068, "leverage": 10, "margin_usdt": 0.08, "notional_usdt": 0.8,
                        "risk_usdt": 0.02, "expires_at": 90_000, "server_ts": 60_000}
                with patch.object(engine, "sercrypto_manual_plan", return_value=plan) as current:
                    guide.set_signal({"id": "altcoin", "symbol": "1000PEPEUSDT"})
                    self.assertEqual(guide.status.text(), "Вход доступен ещё 00:30")
                    with patch.object(QDesktopServices, "openUrl") as open_url:
                        guide.open_contract.click()
                        self.assertEqual(open_url.call_args.args[0].toString(),
                                         "https://www.bybit.com/trade/usdt/1000PEPEUSDT")
                    guide.copy_buttons["take_profit"].click()
                    self.assertEqual(app.clipboard().text(), "0.007150")
                    current.side_effect = ValueError("Окно входа по сигналу закрыто.")
                    guide.refresh()
                    self.assertFalse(guide.copy_buttons["quantity"].isEnabled())
                    self.assertEqual(guide.values["stop_loss"].text(), "")
                    self.assertEqual(guide.values["symbol"].text(), "1000PEPEUSDT")
                guide.reject()
                self.assertFalse(guide.timer.isActive())
            finally:
                window.timer.stop()
                window.close()
                app.processEvents()

    def test_desktop_uses_python_even_with_saved_model_preferences(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QSettings
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QApplication, QLabel, QPushButton
        from terminal.desktop import AssistantWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory, running_terminal(directory) as (market, engine):
            prefs = QSettings(str(Path(directory) / "prefs.ini"), QSettings.Format.IniFormat)
            prefs.setValue("model_provider/replay", "web")
            prefs.setValue("model_api/url", "https://example.invalid/v1")
            with patch("terminal.desktop.QSettings", return_value=prefs):
                window = AssistantWindow(market, engine, QIcon())
            try:
                self.assertEqual(engine.status()["analysis_mode"], "continuous")
                self.assertIn("Python", engine.status()["provider"]["name"])
                self.assertTrue(any("Python" in label.text() for label in window.findChildren(QLabel)))
                self.assertFalse(any("Скачать и проверить Qwen" in button.text()
                                     for button in window.findChildren(QPushButton)))
                self.assertEqual((window.capital_balance.value(), window.capital_leverage.value()), (50, 10))
                window.capital_balance.setValue(75)
                window.capital_leverage.setValue(8)
                next(button for button in window.findChildren(QPushButton)
                     if button.text() == "Сохранить баланс и плечо").click()
                self.assertEqual(engine.settings()["capital"]["balance_usdt"], 75)
                self.assertEqual(window.trading.leverage.currentData(), 8)
            finally:
                window.timer.stop()
                window.close()
                app.processEvents()

    def test_qt_market_transport_delivers_messages_and_reports_disconnect(self):
        from PySide6.QtCore import QObject, QTimer, Signal
        from PySide6.QtNetwork import QAbstractSocket
        from PySide6.QtWidgets import QApplication
        from terminal.desktop_socket import DesktopSocket

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        states = QAbstractSocket.SocketState

        class FakeSocket(QObject):
            connected = Signal()
            disconnected = Signal()
            errorOccurred = Signal(object)
            textMessageReceived = Signal(str)

            status = states.UnconnectedState

            def state(self):
                return self.status

            def setMaxAllowedIncomingMessageSize(self, size):
                pass

            def open(self, url):
                self.status = states.HostLookupState
                QTimer.singleShot(0, self.connect_now)

            def connect_now(self):
                self.status = states.ConnectedState
                self.connected.emit()

            def sendTextMessage(self, text):
                QTimer.singleShot(0, lambda: self.textMessageReceived.emit(text))
                return len(text)

            def abort(self):
                self.status = states.UnconnectedState
                self.disconnected.emit()

        with patch("terminal.desktop_socket.QWebSocket", FakeSocket):
            socket = DesktopSocket("wss://stream.bybit.com/v5/public/linear", timeout=1)
            socket.settimeout(.015)
            socket.send('{"op":"pong"}')
            self.assertEqual(socket.recv(), '{"op":"pong"}')
            with self.assertRaises(TimeoutError):
                socket.recv()
            socket.close()
            with self.assertRaises(ConnectionError):
                socket.recv()
        app.processEvents()

    def test_native_window_opens_a_virtual_trade_and_exports_report_without_http(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QIcon
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox
        from terminal.desktop import AssistantWindow
        from terminal.engine import SyntheticProvider

        app = QApplication.instance() or QApplication([])
        app.setStyleSheet((PROJECT / "assets" / "desktop.qss").read_text(encoding="utf-8"))

        def wait_until(condition):
            end = time.monotonic() + 3
            while not condition() and time.monotonic() < end:
                QTest.qWait(20)
            self.assertTrue(condition())

        def click(item):
            QTest.mouseClick(item, Qt.MouseButton.LeftButton)
            app.processEvents()

        with tempfile.TemporaryDirectory() as directory, running_terminal(directory, provider=SyntheticProvider()) as (market, engine):
            wait_until(lambda: market.health()["fresh"])
            opened_sources = []
            window = AssistantWindow(market, engine, QIcon(str(PROJECT / "assets" / "app-icon.png")),
                                     launch_source=opened_sources.append)
            window.show()
            try:
                self.assertTrue(window.source_button.isVisible())
                self.assertEqual(window.source_button.text(), "Открыть Bybit")
                click(window.source_button)
                self.assertEqual(opened_sources.pop(), "bybit")
                click(window.start)
                wait_until(window.confirm.isEnabled)
                self.assertTrue(window.other_box.isVisible())
                click(window.asset_buttons["ETHUSDT"])
                click(window.interval_buttons["5"])
                self.assertEqual((window.symbol, window.interval), ("ETHUSDT", "5"))
                self.assertTrue(window.chart.grab().size().width() > 200)
                with patch.object(QInputDialog, "getText", return_value=("", True)):
                    click(window.confirm)
                trades = engine.list_trades()
                self.assertEqual(len(trades), 1)
                self.assertEqual(trades[0]["symbol"], "ETHUSDT")
                self.assertIsNone(trades[0]["deadline_at"])
                with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    click(window.close_trade)
                self.assertEqual(engine.list_trades()[0]["status"], "CLOSED")
                click(window.pause)
                self.assertEqual(engine.status()["status"], "PAUSED")
                click(window.pause)
                click(window.stop)
                self.assertEqual(engine.status()["status"], "STOPPED")
                click(window.nav[1])
                self.assertEqual(window.trade_table.rowCount(), 1)
                report = Path(directory) / "report.json"
                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(report), "JSON (*.json)")):
                    window._save_report()
                self.assertEqual(json.loads(report.read_text())["stats"]["closed_trades"], 1)
                for view in window.nav[2:5]:
                    click(view)
                from PySide6.QtWidgets import QPushButton
                click(next(button for button in window.findChildren(QPushButton)
                           if button is not window.source_button and button.text() == "Открыть Bybit"))
                self.assertEqual(opened_sources, ["bybit"])
            finally:
                window.timer.stop()
                window.close()

    def test_trading_page_places_and_cancels_orders_without_a_model_session(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QApplication
        from terminal.desktop import AssistantWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory, running_terminal(directory) as (market, engine):
            deadline = time.monotonic() + 4
            while not market.health()["fresh"] and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(market.health()["fresh"])
            window = AssistantWindow(market, engine, QIcon())
            window.show()
            try:
                next(control for control in window.nav if control.text() == "Торговля").click()
                app.processEvents()
                page = window.trading
                self.assertIs(window.views.currentWidget(), page)
                self.assertGreater(page.bids.rowCount(), 0)
                page.long.click()
                self.assertEqual(page.positions_table.rowCount(), 1)
                page.positions_table.selectRow(0)
                page.close_position.click()
                self.assertEqual(page.closed_table.rowCount(), 1)
                page.kind.setCurrentIndex(page.kind.findData("LIMIT"))
                page.limit_price.setText(str(market.snapshot("BTCUSDT")["bid"] * .95))
                page.long.click()
                self.assertEqual(page.open_table.rowCount(), 1)
                page.tabs.setCurrentIndex(1)
                page.open_table.selectRow(0)
                page.cancel_order.click()
                self.assertEqual(page.open_table.rowCount(), 0)
                self.assertEqual([row["status"] for row in engine.paper.orders()], ["CANCELLED", "FILLED"])
                self.assertEqual(engine.status()["status"], "IDLE")
            finally:
                window.timer.stop()
                window.close()
