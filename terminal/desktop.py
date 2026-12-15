"""Native Qt application for the shared trading simulator and market engine."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from PySide6.QtCore import QProcess, QSettings, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame,
                               QGridLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMainWindow,
                               QMessageBox, QProgressBar, QPushButton, QScrollArea, QSpinBox, QStackedWidget,
                               QSystemTrayIcon, QTabWidget, QTextEdit, QVBoxLayout, QWidget)

from .desktop_chart import CandleChart
from .capital import MAX_LEVERAGE
from .desktop_sercrypto import SerCryptoGuide
from .desktop_trading import TradingPage
from .desktop_widgets import button, countdown, fmt, label, panel, quote_fmt, set_rows, stamp, table
from .level_hold import PROFILE as LEVEL_HOLD_PROFILE
from .market import SYMBOLS, market_symbols
from .runtime import DEFAULT_DATA, PROJECT, RuntimeInUse, running_terminal
from .sercrypto import PROFILE as SERCRYPTO_PROFILE, STRATEGY_IDS as SERCRYPTO_STRATEGIES

APP_ID = "local.trading.Assistant"
APP_NAME = "Торговый ассистент"
ALTCOIN_STRATEGIES = (*SERCRYPTO_STRATEGIES, LEVEL_HOLD_PROFILE)
ACTIONS = {"LONG": "Вверх", "SHORT": "Вниз", "WAIT": "Не входить"}
SESSIONS = {"IDLE": "Сессия не начата", "RUNNING": "Сессия идёт", "PAUSED": "Сессия на паузе",
            "DEGRADED": "Сессия ограничена", "STOPPED": "Сессия завершена"}
SIGNALS = {"ACTIVE": "Действует", "WAIT": "Пропуск", "EXPIRED": "Истёк", "CANCELLED": "Отменён",
           "CONFIRMED": "Вход подтверждён"}
EXITS = {"MANUAL": "Закрыта вручную", "TIME": "По таймеру", "SL": "Стоп", "TP": "Цель", "NET_PROFIT": "Чистый плюс",
         "NET_PROFIT_30M": "Чистый плюс после 30 мин",
         "COST_TARGET": "Цель по издержкам", "PROFIT_PULLBACK": "Откат от прибыли",
         "SETUP_FAILED": "Сценарий сорвался", "BUFFERED_TRAIL": "Защита прибыли",
         "NO_QUOTE": "Нет котировки выхода", "LIQUIDATION": "Расчётная ликвидация"}


class AssistantWindow(QMainWindow):
    def __init__(self, market, engine, icon, *, launch_source=None):
        super().__init__()
        self.market, self.engine = market, engine
        self.launch_source = launch_source
        self.bybit_mode = market.health()["source"] == "bybit"
        self.contracts = market_symbols("bybit" if self.bybit_mode else "replay")
        self.preferences = QSettings(APP_ID, "desktop")
        self.symbol, self.interval = "BTCUSDT", "1"
        self.snapshot, self.decision, self.position, self.session = {}, None, None, None
        self.sercrypto_guide = None
        self.clock = 0
        self.page_refreshed_at = 0
        self.signals, self.trade_status = [], {}
        self.notified = set()
        self.views = QStackedWidget()
        self.nav = []
        self.setWindowTitle(f"{APP_NAME} · Bybit" if self.bybit_mode else APP_NAME)
        self.setWindowIcon(icon)
        self.icon = icon
        self.resize(1380, 900)
        self.setMinimumSize(840, 640)
        self.setCentralWidget(self._layout())
        self.tray = QSystemTrayIcon(icon, self)
        self.tray_enabled = QSystemTrayIcon.isSystemTrayAvailable()
        self.tray.setToolTip(APP_NAME)
        self.tray.messageClicked.connect(self._bring_forward)
        if self.tray_enabled and self.notify_toggle.isChecked():
            self.tray.show()
        self.timer = QTimer(self)
        self.timer.setInterval(600)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def _layout(self):
        root = QWidget()
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        header = QFrame(objectName="header")
        top = QHBoxLayout(header)
        top.setContentsMargins(22, 13, 22, 13)
        logo = QLabel()
        logo.setPixmap(self.icon.pixmap(30, 30))
        top.addWidget(logo)
        top.addWidget(label(APP_NAME, "brand"))
        top.addStretch()
        self.source = label("Подключение", "source")
        top.addWidget(self.source)
        if self.launch_source:
            self.source_button = self._source_switch_button(kind="primary" if not self.bybit_mode else "")
            top.addWidget(self.source_button)
        self.time = label("—", "muted")
        top.addWidget(self.time)
        outer.addWidget(header)
        body = QHBoxLayout()
        body.setSpacing(0)
        side = QFrame(objectName="sidebar")
        side.setFixedWidth(167)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(11, 17, 11, 14)
        pages = (("Ассистент", self._market_page), ("Журнал", self._journal_page), ("Статистика", self._stats_page),
                 ("Диагностика", self._diagnostics_page), ("Настройки", self._settings_page),
                 ("Торговля", self._trading_page))
        for index, (title, build) in enumerate(pages):
            nav = button(title, lambda checked, page=index: self._open_page(page), kind="nav", toggle=True)
            self.nav.append(nav)
            if index == len(pages) - 1:
                side_layout.insertWidget(0, nav)
            else:
                side_layout.addWidget(nav)
            self.views.addWidget(build())
        landing = len(pages) - 1 if self.bybit_mode else 0
        self.views.setCurrentIndex(landing)
        self.nav[landing].setChecked(True)
        side_layout.addStretch()
        side_layout.addWidget(label("Виртуальная торговля", "muted", wrap=True))
        body.addWidget(side)
        body.addWidget(self.views, 1)
        outer.addLayout(body, 1)
        return root

    @staticmethod
    def _page(title):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(20, 16, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(label(title, "heading"))
        return widget, layout

    def _market_page(self):
        page, layout = self._page("Ассистент")
        session_box, session_layout = panel()
        row = QHBoxLayout()
        self.session_title = label("Сессия не начата", "section")
        self.session_time = label("—", "muted")
        row.addWidget(self.session_title)
        row.addWidget(self.session_time)
        row.addStretch()
        self.start = button("Начать сессию", lambda: self._perform(self.engine.start_session), kind="primary")
        self.pause = button("Пауза", self._pause)
        self.stop = button("Завершить", lambda: self._perform(self.engine.stop_session, self.session["id"]))
        for item in (self.start, self.pause, self.stop):
            row.addWidget(item)
        session_layout.addLayout(row)
        catalog = self.engine.strategies()
        self.strategy_cards = {item["id"]: item for item in catalog["strategies"]}
        strategy_row = QHBoxLayout()
        self.strategy_active = label("", "muted", wrap=True)
        self.strategy_choice = QComboBox()
        self.strategy_choice.setAccessibleName("Стратегия")
        for strategy in self.strategy_cards.values():
            self.strategy_choice.addItem(strategy["name"], strategy["id"])
        self.strategy_choice.setPlaceholderText("Выбрать стратегию")
        self.strategy_choice.setCurrentIndex(self.strategy_choice.findData(catalog["selected"]))
        self.strategy_choice.currentIndexChanged.connect(self._refresh_strategy_actions)
        self.strategy_apply = button("Применить", lambda: self._perform(self.engine.choose_strategy,
                                                                       self.strategy_choice.currentData()))
        self.strategy_details = button("Правила и результаты", self._show_strategy)
        self.strategy_panel = QWidget()
        self.strategy_panel.setLayout(strategy_row)
        strategy_row.setContentsMargins(0, 0, 0, 0)
        strategy_row.addWidget(self.strategy_choice, 1)
        strategy_row.addWidget(self.strategy_apply)
        strategy_row.addWidget(self.strategy_details)
        strategy_row.addWidget(button("Отбор альткоинов", self._show_watchlist))
        self.strategy_panel.setVisible(bool(self.strategy_cards))
        self.strategy_active.setVisible(bool(self.strategy_cards))
        session_layout.addWidget(self.strategy_panel)
        session_layout.addWidget(self.strategy_active)
        self.progress = QProgressBar()
        self.progress.setRange(0, 5400)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        session_layout.addWidget(self.progress)
        layout.addWidget(session_box)
        self.other_box, other_layout = panel()
        next_row = QHBoxLayout()
        self.other_text = label()
        self.other_symbol = "ETHUSDT"
        next_row.addWidget(self.other_text)
        next_row.addStretch()
        next_row.addWidget(button("Открыть график", lambda: self._select_asset(self.other_symbol)))
        other_layout.addLayout(next_row)
        self.other_box.hide()
        layout.addWidget(self.other_box)
        wallet_box, wallet_layout = panel()
        wallet_row = QHBoxLayout()
        self.wallet_balance = label("Виртуальный баланс", "section", wrap=True)
        wallet_row.addWidget(self.wallet_balance, 1)
        self.leverage_buttons = {}
        for value in (1, 3, 5, 10, 20):
            control = button(f"{value}×", lambda checked, value=value: self._quick_leverage(value), toggle=True)
            control.setToolTip(f"Плечо для новых виртуальных позиций {value}×")
            wallet_row.addWidget(control)
            self.leverage_buttons[value] = control
        wallet_row.addWidget(button("Настроить", lambda: self._open_page(4)))
        wallet_layout.addLayout(wallet_row)
        self.wallet_summary = label("", "muted", wrap=True)
        wallet_layout.addWidget(self.wallet_summary)
        layout.addWidget(wallet_box)
        split = QHBoxLayout()
        graph, chart_layout = panel()
        controls = QHBoxLayout()
        self.asset_buttons = {symbol: button(symbol.replace("USDT", "/USDT"),
                                             lambda checked, value=symbol: self._select_asset(value), toggle=True)
                              for symbol in SYMBOLS}
        for item in self.asset_buttons.values():
            controls.addWidget(item)
        self.chart_alt = QComboBox()
        self.chart_alt.setAccessibleName("Альткоин графика")
        self.chart_alt.addItem("Альткоины", None)
        for symbol in self.contracts[len(SYMBOLS):]:
            self.chart_alt.addItem(symbol.replace("USDT", "/USDT"), symbol)
        self.chart_alt.currentIndexChanged.connect(lambda _: self._select_asset(self.chart_alt.currentData()))
        controls.addWidget(self.chart_alt)
        self.chart_alt.setVisible(self.bybit_mode)
        controls.addStretch()
        self.interval_buttons = {interval: button(f"{interval}м", lambda checked, value=interval: self._select_interval(value),
                                                   toggle=True) for interval in ("1", "5", "15")}
        for item in self.interval_buttons.values():
            controls.addWidget(item)
        chart_layout.addLayout(controls)
        quote = QHBoxLayout()
        self.quote = label("—", "price")
        self.quote_detail = label("", "muted")
        quote.addWidget(self.quote)
        quote.addStretch()
        quote.addWidget(self.quote_detail)
        chart_layout.addLayout(quote)
        readout = QHBoxLayout()
        self.ohlc = label("Свечи и объём", "muted")
        readout.addWidget(self.ohlc)
        readout.addStretch()
        for text, action in (("−", lambda: self.chart.zoom(1.2)), ("+", lambda: self.chart.zoom(.83)),
                             ("Сброс", lambda: self.chart.reset())):
            readout.addWidget(button(text, action))
        chart_layout.addLayout(readout)
        self.chart = CandleChart()
        self.chart.candleChanged.connect(self._show_ohlc)
        chart_layout.addWidget(self.chart, 1)
        self.connection = label("Ожидаем данные", "muted")
        chart_layout.addWidget(self.connection)
        split.addWidget(graph, 1)
        stack = QVBoxLayout()
        decision_box, decision_layout = panel()
        decision_box.setMinimumWidth(250)
        decision_box.setMaximumWidth(340)
        decision_layout.addWidget(label("Торговый сигнал", "section"))
        self.action_name = label("Не входить", "decision")
        decision_layout.addWidget(self.action_name)
        self.reason = label("Дождись начала сессии.", wrap=True)
        decision_layout.addWidget(self.reason)
        self.signal_ticket = QWidget()
        ticket_layout = QVBoxLayout(self.signal_ticket)
        ticket_layout.setContentsMargins(0, 0, 0, 0)
        grid = QGridLayout()
        self.ticket_fields = {}
        for index, (key, title) in enumerate((("entry", "Вход"), ("quantity", "Количество монет"),
                                              ("stop", "Стоп"), ("target", "Цель"))):
            caption, value = label(title, "muted"), label("—", "quoteNumber")
            copy = button("📋", lambda checked, key=key: self._copy_ticket(key))
            copy.setToolTip(f"Скопировать · {title.lower()}")
            copy.setAccessibleName(copy.toolTip())
            copy.setFixedWidth(40)
            grid.addWidget(caption, index, 0)
            grid.addWidget(value, index, 1)
            grid.addWidget(copy, index, 2)
            self.ticket_fields[key] = (caption, value, copy)
        ticket_layout.addLayout(grid)
        self.levels = label("", "muted", wrap=True)
        ticket_layout.addWidget(self.levels)
        self.copy_plan = button("Копировать план", lambda: self._copy_ticket("plan"))
        ticket_layout.addWidget(self.copy_plan)
        self.open_signal_market = button("Подставить в форму", self._open_signal_market)
        ticket_layout.addWidget(self.open_signal_market)
        self.signal_ticket.hide()
        decision_layout.addWidget(self.signal_ticket)
        decisions = QHBoxLayout()
        self.confirm = button("Подтвердить вход", self._confirm, kind="primary")
        self.details = button("Подробнее", lambda: self._details(self.decision))
        decisions.addWidget(self.confirm)
        decisions.addWidget(self.details)
        decision_layout.addLayout(decisions)
        self.bybit_guide = button("Как открыть сделку на Bybit", self._show_sercrypto_guide)
        self.bybit_guide.hide()
        decision_layout.addWidget(self.bybit_guide)
        stack.addWidget(decision_box)
        trade_box, trade_layout = panel()
        trade_layout.addWidget(label("Виртуальная позиция", "section"))
        self.trade_text = label("Позиции нет.", "muted", wrap=True)
        trade_layout.addWidget(self.trade_text)
        self.close_trade = button("Закрыть позицию", self._close_trade)
        trade_layout.addWidget(self.close_trade)
        stack.addWidget(trade_box)
        stack.addStretch()
        split.addLayout(stack)
        layout.addLayout(split, 1)
        return page

    def _show_watchlist(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Отбор альткоинов")
        layout = QVBoxLayout(dialog)
        layout.addWidget(label("Список наблюдения", "section"))
        layout.addWidget(label("На закрытых свечах H4: изменение монеты за сутки от 5%, BTC в пределах ±2%, "
                               "разница в сторону движения от 4 п. п.", "muted", wrap=True))
        status = label("Запрашиваем данные Bybit…", "muted", wrap=True)
        layout.addWidget(status)
        grid = table(("Контракт", "За 24 ч", "Разница с BTC", "Оборот, USDT"))
        layout.addWidget(grid)
        layout.addWidget(button("Закрыть", dialog.accept), alignment=Qt.AlignmentFlag.AlignRight)

        def refresh():
            snapshot = self.market.relative_watchlist()
            state = snapshot["status"]
            messages = {
                "replay": "Открой режим Bybit для просмотра рынка.",
                "loading": "Запрашиваем закрытые свечи Bybit…",
                "unavailable": "Bybit пока недоступен. Попробуем получить данные снова.",
                "stale": "Предыдущий расчёт. Запрашиваем свежие свечи.",
                "btc_active": "BTC вышел за пределы ±2% за сутки. Отбор пропущен.",
                "partial": "Bybit вернул свечи по части контрактов.",
                "ready": ("Совпадений по условиям нет." if not snapshot["items"] else "Отобрано "
                          + str(len(snapshot["items"])) + " контрактов."),
            }
            parts = [messages[state]]
            if snapshot["as_of"]:
                btc_change = f"{snapshot['btc_change_pct']:+.2f}".replace(".", ",")
                parts.append(f"Свечи на {stamp(snapshot['as_of'])} · BTC {btc_change}%")
                if state != "btc_active":
                    parts.append(f"Проверено {snapshot['screened']} из {snapshot['universe']}")
            status.setText(" ".join(parts))
            set_rows(grid, [(item["symbol"], f"{item['change_pct']:+.2f}%".replace(".", ","),
                             f"{item['excess_pp']:+.2f} п. п.".replace(".", ",", 1),
                             fmt(item["turnover_usdt"], 0)) for item in snapshot["items"]])

        timer = QTimer(dialog)
        timer.timeout.connect(refresh)
        refresh()
        timer.start(2500)
        dialog.resize(690, 500)
        dialog.exec()
        timer.stop()

    def _refresh_strategy_actions(self, *_):
        if not self.strategy_cards:
            return
        status = self.engine.status()
        selected = status["strategy_profile"]
        active = status.get("session") and status["session"]["status"] in ("RUNNING", "PAUSED")
        choice = self.strategy_choice.currentData()
        self.strategy_apply.setEnabled(bool(choice and choice != selected and not active and not self.position))
        self.strategy_active.setText(f"В работе · {self.strategy_cards[selected]['name']}" if selected in self.strategy_cards else "")
        self.bybit_guide.setVisible(selected in SERCRYPTO_STRATEGIES or choice in SERCRYPTO_STRATEGIES)

    def _show_strategy(self):
        card = self.strategy_cards.get(self.strategy_choice.currentData())
        if card is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(card["name"])
        layout = QVBoxLayout(dialog)
        text = QTextEdit()
        text.setReadOnly(True)
        sections = [card["name"], card["market"], card["summary"]]
        for title, key in (("Условия входа", "entry"), ("Риск и выход", "risk"), ("Результаты тестов", "results")):
            sections.append(title + "\n" + "\n".join("• " + entry for entry in card[key]))
        text.setPlainText("\n\n".join(sections))
        layout.addWidget(text)
        layout.addWidget(button("Закрыть", dialog.accept), alignment=Qt.AlignmentFlag.AlignRight)
        dialog.resize(650, 510)
        dialog.exec()

    def _trading_page(self):
        self.trading = TradingPage(self.market, self.engine, lambda: self._open_page(0))
        return self.trading

    def _journal_page(self):
        page, layout = self._page("Журнал")
        row = QHBoxLayout()
        self.journal_symbol = QComboBox()
        self.journal_symbol.addItems(["Все контракты", *self.contracts])
        self.journal_symbol.currentIndexChanged.connect(self._refresh_journal)
        self.journal_action = QComboBox()
        self.journal_action.addItem("Все решения", None)
        for action, title in ACTIONS.items():
            self.journal_action.addItem(title, action)
        self.journal_action.currentIndexChanged.connect(self._refresh_journal)
        self.journal_session = QComboBox()
        self.journal_session.addItem("Все сессии", None)
        self.journal_session.currentIndexChanged.connect(self._refresh_journal)
        row.addWidget(self.journal_symbol)
        row.addWidget(self.journal_action)
        row.addWidget(self.journal_session, 1)
        row.addWidget(button("Сохранить отчёт", self._save_report))
        layout.addLayout(row)
        tabs = QTabWidget()
        self.signal_table = table(("Время", "Контракт", "Решение", "Статус", "Причина"))
        self.signal_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.signal_table.cellDoubleClicked.connect(lambda index, column: self._details(self.journal_signals[index]))
        self.trade_table = table(("Время", "Контракт", "Направление", "Вход", "Выход", "Итог, USDT", "Статус", "Разбор"))
        self.trade_table.cellDoubleClicked.connect(lambda index, column: self._trade_review(self.journal_trades[index]))
        tabs.addTab(self.signal_table, "Решения")
        tabs.addTab(self.trade_table, "Сделки")
        layout.addWidget(tabs, 1)
        return page

    def _stats_page(self):
        page, layout = self._page("Статистика")
        self.stats_session = QComboBox()
        self.stats_session.addItem("Все сессии", None)
        self.stats_session.currentIndexChanged.connect(self._refresh_stats)
        layout.addWidget(self.stats_session, alignment=Qt.AlignmentFlag.AlignLeft)
        self.metrics = {}
        grid = QGridLayout()
        metrics = (("net_pnl", "Чистый результат, USDT"), ("closed_trades", "Закрытые сделки"),
                   ("win_rate", "Доля прибыльных"), ("max_drawdown", "Максимальная просадка"),
                   ("fees", "Комиссии, USDT"), ("signal_coverage", "Доля решений со входом"),
                   ("latency_p95_ms", "Задержка P95, мс"), ("gapped_trades", "Сделки с разрывами данных"),
                   ("forecast_brier", "Ошибка Брайера · 0,250 при 50/50"), ("forecasts_scored", "Оценено прогнозов"))
        for index, (name, title) in enumerate(metrics):
            card, items = panel()
            items.addWidget(label(title, "muted", wrap=True))
            self.metrics[name] = label("—", "price")
            items.addWidget(self.metrics[name])
            grid.addWidget(card, index // 2, index % 2)
        layout.addLayout(grid)
        layout.addStretch()
        return page

    def _diagnostics_page(self):
        page, layout = self._page("Диагностика")
        card, contents = panel()
        self.diagnostics = label("—", wrap=True)
        contents.addWidget(self.diagnostics)
        layout.addWidget(card)
        self.logs = table(("Время", "Уровень", "Событие"))
        self.logs.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.logs, 1)
        return page

    def _settings_page(self):
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        page, layout = self._page("Настройки")
        if self.launch_source:
            source_card, source_layout = panel()
            source_layout.addWidget(label("Источник котировок", "section"))
            source_layout.addWidget(label("Публичный поток Bybit" if self.bybit_mode else "Синтетические данные", "muted"))
            source_layout.addWidget(self._source_switch_button(),
                                    alignment=Qt.AlignmentFlag.AlignLeft)
            layout.addWidget(source_card)
        card, contents = panel()
        contents.addWidget(label("Уведомления", "section"))
        self.sound = QCheckBox("Звуковой сигнал")
        self.sound.setChecked(self.preferences.value("sound", False, type=bool))
        self.sound.toggled.connect(lambda enabled: self.preferences.setValue("sound", enabled))
        self.notify_toggle = QCheckBox("Системные уведомления KDE")
        self.notify_toggle.setChecked(self.preferences.value("notifications", False, type=bool))
        self.notify_toggle.toggled.connect(self._toggle_notifications)
        contents.addWidget(self.sound)
        contents.addWidget(self.notify_toggle)
        layout.addWidget(card)
        card, contents = panel()
        settings = self.engine.settings()
        contents.addWidget(label("Баланс и плечо", "section"))
        capital_form = QFormLayout()
        self.capital_balance = QDoubleSpinBox()
        self.capital_balance.setDecimals(2)
        self.capital_balance.setRange(0.01, 1_000_000_000)
        self.capital_balance.setSuffix(" USDT")
        self.capital_balance.setValue(settings["capital"]["balance_usdt"])
        self.capital_leverage = QSpinBox()
        self.capital_leverage.setRange(1, MAX_LEVERAGE)
        self.capital_leverage.setSuffix("×")
        self.capital_leverage.setValue(settings["capital"]["leverage"])
        capital_form.addRow("Баланс симулятора", self.capital_balance)
        capital_form.addRow("Плечо для новых позиций", self.capital_leverage)
        contents.addLayout(capital_form)
        self.capital_summary = label("", "muted", wrap=True)
        self._show_capital(settings["capital"])
        contents.addWidget(self.capital_summary)
        contents.addWidget(button("Сохранить баланс и плечо", self._save_capital), alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(card)
        card, contents = panel()
        contents.addWidget(label("Параметры симулятора", "section"))
        self.simulator_summary = label(wrap=True)
        self._show_simulator_summary(self.engine.status(), settings)
        contents.addWidget(self.simulator_summary)
        if settings["strategy_profile"] not in ALTCOIN_STRATEGIES and self.engine.continuous:
            adaptive = QCheckBox("Экспериментальная защита выхода")
            adaptive.setToolTip("Для новых виртуальных сделок по ложному пробою.")
            enabled = self.preferences.value("experimental_protection", False, type=bool)
            self.engine.set_experimental_protection(enabled)
            adaptive.setChecked(enabled)
            adaptive.toggled.connect(self._toggle_experimental_protection)
            contents.addWidget(adaptive)
        layout.addWidget(card)
        layout.addStretch()
        scroll.setWidget(page)
        return scroll

    def _show_simulator_summary(self, status, settings):
        mode = settings["analysis_mode"]
        cadence = {"screen": "скринер каждые 5 минут", "continuous": "постоянно"}.get(mode)
        if cadence is None:
            cadence = f"каждые {settings['cycle_seconds']} секунд"
        horizon = settings["horizon_seconds"]
        holding = f"до {horizon // 60} мин" if horizon else "по уровням выхода"
        self.simulator_summary.setText(
            f"Сессия · {settings['session_seconds'] // 60} мин\n"
            f"Анализ · {status['provider']['name']} · {cadence}\n"
            f"Виртуальная позиция · {holding}\n"
            f"Расчётный риск на виртуальную сделку · до {fmt(settings['signal_max_loss_usdt'])} USDT\n"
            f"Окно входа · {settings['entry_ttl_seconds']} с")

    def _show_capital(self, capital):
        self.capital_summary.setText(f"Доступно {fmt(capital['available_usdt'])} USDT · "
                                     f"До {fmt(capital['max_notional_usdt'])} USDT объёма до округления")

    def _refresh_wallet(self, capital):
        occupied = capital["margin_usdt"]+capital["reserved_usdt"]
        self.wallet_balance.setText(f"Виртуальный баланс   {fmt(capital['current_balance_usdt'])} USDT")
        self.wallet_summary.setText(f"Доступно {fmt(capital['available_usdt'])} USDT · "
                                    f"В позициях и заявках {fmt(occupied)} USDT · Плечо {capital['leverage']}×")
        for value, control in self.leverage_buttons.items():
            control.setChecked(value == capital["leverage"])

    def _quick_leverage(self, value):
        self._perform(self.engine.update_leverage, value)
        self.capital_leverage.setValue(self.engine.leverage)
        self.trading.apply_leverage(self.engine.leverage)

    def _copy_ticket(self, key):
        if self.decision and self.decision["status"] == "ACTIVE":
            value = (self.decision.get("copy_values") or {}).get(key)
            if value:
                QApplication.clipboard().setText(value)
                self.statusBar().showMessage("Скопировано в буфер обмена", 2200)

    def _open_signal_market(self):
        if self.decision and self.decision["status"] == "ACTIVE" and self.trading.prepare_signal(self.decision):
            self._open_page(5)

    def _save_capital(self):
        try:
            capital = self.engine.update_capital(self.capital_balance.value(), self.capital_leverage.value())
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return
        self._show_capital(capital)
        self.trading.apply_leverage(capital["leverage"])
        self.refresh()

    def _toggle_experimental_protection(self, enabled):
        self.engine.set_experimental_protection(enabled)
        self.preferences.setValue("experimental_protection", enabled)

    def _source_switch_button(self, *, kind=""):
        if self.bybit_mode:
            return button("Открыть симулятор", lambda: self.launch_source("replay"), kind=kind)
        return button("Открыть Bybit", lambda: self.launch_source("bybit"), kind=kind)

    def _open_page(self, index):
        self.views.setCurrentIndex(index)
        for count, control in enumerate(self.nav):
            control.setChecked(index == count)
        self.page_refreshed_at = 0
        self.refresh()

    def _select_asset(self, symbol):
        if symbol not in self.contracts:
            return
        if symbol != self.symbol:
            self.symbol = symbol
            self.chart_alt.blockSignals(True)
            self.chart_alt.setCurrentIndex(max(0, self.chart_alt.findData(symbol)))
            self.chart_alt.blockSignals(False)
            self.chart.reset()
        self.refresh()

    def _select_interval(self, interval):
        if interval != self.interval:
            self.interval = interval
            self.chart.reset()
        self.refresh()

    def _show_ohlc(self, candle):
        self.ohlc.setText("  ".join(f"{name} {quote_fmt(candle[key])}" for name, key in
                                     (("О", "open"), ("В", "high"), ("Н", "low"), ("З", "close"))))

    def refresh(self):
        status = self.engine.status()
        self.clock, self.session = status["server_ts"], status.get("session")
        health = self.market.health()
        self.active_strategy = status.get("strategy_profile")
        self.strategy_scan_detail = status.get("strategy_detail", "")
        self.strategy_quotes = status.get("strategy_quotes", {})
        self._refresh_wallet(status["capital"])
        active = self.session and self.session["status"] in ("RUNNING", "PAUSED")
        if self.session and self.active_strategy in ALTCOIN_STRATEGIES:
            self.signals = self.engine.list_signals(self.session["id"], limit=30)
        else:
            self.signals = [signal for symbol in SYMBOLS
                            for signal in self.engine.list_signals(self.session["id"], symbol, limit=1)] if self.session else []
        trades = self.engine.list_trades(limit=20)
        positions = [trade for trade in trades if trade["status"] == "OPEN"]
        self.position = next((trade for trade in positions if trade["symbol"] == self.symbol),
                             next(iter(positions), None))
        self._refresh_strategy_actions()
        self.source.setText("Синтетические данные" if health["source"] == "replay" else
                            "Bybit · онлайн" if health["fresh"] else "Bybit · ожидание данных")
        self.time.setText(stamp(self.clock))
        self.session_title.setText(SESSIONS.get(status["status"], status["status"]))
        remaining = self.session["ends_at"] - self.clock if active else None
        cycle = self.session.get("next_cycle_at") if active else None
        cadence = ("Анализ ленты каждые 10 секунд" if status["analysis_mode"] == "tape" else
                   "Скринер каждые 5 минут" if status["analysis_mode"] == "screen" else
                   "Постоянный анализ" if self.engine.continuous else f"Цикл {countdown(cycle - self.clock if cycle else None)}")
        self.session_time.setText(f"Осталось {countdown(remaining)}   ·   {cadence}")
        self.progress.setMaximum(status["session_seconds"])
        self.progress.setValue(max(0, status["session_seconds"] - (remaining or 0) // 1000) if active else 0)
        self.start.setVisible(not active)
        self.pause.setVisible(bool(active))
        self.pause.setText("Продолжить" if active and self.session["status"] == "PAUSED" else "Пауза")
        self.stop.setVisible(bool(active))
        self._refresh_market(health, status["status"])
        if self.views.currentWidget() is self.trading:
            self.trading.refresh(self.clock, force=not self.page_refreshed_at)
        if self.clock - self.page_refreshed_at >= 2400:
            self.page_refreshed_at = self.clock
            view = self.views.currentIndex()
            if view == 1:
                self._refresh_journal()
            elif view == 2:
                self._refresh_stats()
            elif view == 3:
                self._refresh_diagnostics(health, status)
            elif view == 4:
                settings = self.engine.settings()
                self._show_capital(settings["capital"])
                self._show_simulator_summary(status, settings)
        self._notify_events(trades, status["status"])

    def _usable(self, signal, snapshot):
        return (signal and signal["status"] == "ACTIVE" and signal.get("expires_at", 0) > self.clock
                and snapshot.get("fresh") and not self.position)

    def _refresh_market(self, health, status):
        self.snapshot = self.market.snapshot(self.symbol)
        self.decision = next((item for item in self.signals if item["symbol"] == self.symbol), None)
        sercrypto = self.active_strategy in SERCRYPTO_STRATEGIES
        tape = self.active_strategy == LEVEL_HOLD_PROFILE
        altcoins = sercrypto or tape
        if altcoins:
            candidates = [item for item in self.signals if item["status"] == "ACTIVE"]
            self.decision = next((item for item in candidates if self.strategy_quotes.get(item["symbol"], {}).get("fresh")),
                                 next(iter(candidates), None))
            if sercrypto and self.sercrypto_guide and self.sercrypto_guide.isVisible() and not self.sercrypto_guide.signal_id and self.decision:
                self.sercrypto_guide.set_signal(self.decision)
        execution_quote = (self.strategy_quotes.get(self.decision["symbol"], {}) if
                           self.decision and altcoins else self.snapshot)
        self.other_symbol = "ETHUSDT" if self.symbol == "BTCUSDT" else "BTCUSDT"
        other = next((item for item in self.signals if item["symbol"] == self.other_symbol), None)
        show_other = (not altcoins and status == "RUNNING"
                      and self._usable(other, self.market.snapshot(self.other_symbol)))
        self.other_box.setVisible(bool(show_other))
        if show_other:
            self.other_text.setText(f"Сигнал по {self.other_symbol} · {ACTIONS[other['action']]} · "
                                    f"{countdown(other['expires_at'] - self.clock)}")
        for value, control in self.asset_buttons.items():
            control.setChecked(value == self.symbol)
        for value, control in self.interval_buttons.items():
            control.setChecked(value == self.interval)
        self.quote.setText(f"{quote_fmt(self.snapshot.get('price'))} USDT")
        self.quote_detail.setText(f"Покупка  {quote_fmt(self.snapshot.get('bid'))}     Продажа  {quote_fmt(self.snapshot.get('ask'))}")
        self.connection.setText(health["detail"] if self.snapshot.get("fresh") else f"Котировка устарела · {health['detail']}")
        active = status == "RUNNING" and self._usable(self.decision, execution_quote)
        position_here = self.position and self.position["symbol"] == self.symbol
        self.action_name.setText((f"{self.decision['symbol']} · " if altcoins else "")
                                 + ACTIONS[self.decision["action"]] if active else "Не входить")
        self.action_name.setStyleSheet({"LONG": "color: #55dcb5", "SHORT": "color: #f6809b"}.get(
            self.decision["action"] if active else "", "color: #c2b8e4"))
        explanation = "Дождись начала сессии."
        if status == "PAUSED":
            explanation = "Сессия на паузе."
        elif self.position:
            explanation = f"Уже открыта виртуальная позиция по {self.position['symbol']}."
        elif status in ("RUNNING", "DEGRADED"):
            if altcoins and self.decision is None:
                explanation = self.strategy_scan_detail or "Ожидаем проверку альткоинов Bybit."
            elif not execution_quote.get("fresh"):
                explanation = "Нужна свежая котировка."
            elif self.decision:
                explanation = self.decision.get("cancellation_reason") or self.decision["reason"]
                if self.decision["status"] == "EXPIRED":
                    explanation = "Срок сигнала истёк."
            else:
                explanation = "Ожидаем решение для контракта."
        self.reason.setText(explanation if len(explanation) <= 260 else explanation[:257].rstrip() + "…")
        self.confirm.setText("Подтвердить вход по рынку" if tape else
                             "Виртуальный вход" if sercrypto else "Подтвердить вход")
        self.confirm.setEnabled(bool(active and not self.decision.get("limit_state")))
        self.details.setEnabled(self.decision is not None)
        if active:
            signal = self.decision
            ticket = signal.get("copy_values") or {}
            for key, (caption, value, copy) in self.ticket_fields.items():
                if key == "entry":
                    caption.setText("Лимитная цена" if signal.get("entry_kind") == "POST_ONLY" else "Вход")
                value.setText(ticket.get("entry_range" if key == "entry" else key) or "—")
                copy.setEnabled(bool(ticket.get(key)))
            text = (f"Маржа {fmt(signal.get('margin_usdt'))} USDT · {signal['leverage']}×\n"
                    f"Действует ещё {countdown(signal['expires_at'] - self.clock)}")
            if cost := signal.get("cost_preview"):
                text += (f"\nНа цели +{fmt(cost['net_at_target_usdt'], 4)} · на стопе −{fmt(cost['loss_at_stop_usdt'], 4)} USDT"
                         f"\nКомиссия входа {fmt(cost['entry_fee_usdt'], 4)} USDT · спред {fmt(cost['spread_pct'], 4)}%")
            self.levels.setText(text)
            self.copy_plan.setEnabled(bool(ticket.get("plan")))
            self.open_signal_market.setVisible(signal["symbol"] in self.contracts)
        self.signal_ticket.setVisible(bool(active))
        if self.position:
            trade = self.position
            self.trade_text.setText(f"{trade['symbol']} · {ACTIONS[trade['action']]} · "
                                    f"открыта {countdown(self.clock - trade['opened_at'])}\n"
                                    f"Вход  {quote_fmt(trade['entry_price'])}   Стоп  {quote_fmt(trade['stop_loss'])}"
                                    f"   Цель  {quote_fmt(trade['take_profit'])}\n"
                                    f"Маржа {fmt(trade.get('margin'))} USDT · комиссии {fmt(trade.get('fees'), 4)} USDT")
        else:
            self.trade_text.setText("Позиции нет.")
        self.close_trade.setVisible(bool(self.position))
        self.close_trade.setEnabled(bool(self.position and self.engine.execution_snapshot(
            self.position["symbol"], self.position.get("execution_profile")).get("fresh")))
        if self.views.currentIndex() == 0:
            item = self.position if position_here else self.decision if active and self.decision["symbol"] == self.symbol else None
            levels = {"stop": item.get("stop_loss"), "target": item.get("take_profit"),
                      "entry": item.get("entry_price", item.get("entry_low"))} if item else {}
            self.chart.set_data(self.market.candles(self.symbol, self.interval, 160), levels)

    def _fill_sessions(self, combo):
        sessions = self.engine.list_sessions(limit=80)
        known = [entry["id"] for entry in sessions]
        if getattr(combo, "known_sessions", None) != known:
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("Все сессии", None)
            for item in sessions:
                combo.addItem("Ручная торговля" if item["status"] == "MANUAL" else stamp(item["started_at"]), item["id"])
            combo.setCurrentIndex(max(0, combo.findData(current)))
            combo.blockSignals(False)
            combo.known_sessions = known

    def _refresh_journal(self):
        self._fill_sessions(self.journal_session)
        session = self.journal_session.currentData()
        symbol = self.journal_symbol.currentText() if self.journal_symbol.currentIndex() else None
        action = self.journal_action.currentData()
        self.journal_signals = [signal for signal in self.engine.list_signals(session, symbol, 200)
                                if action is None or signal["action"] == action]
        set_rows(self.signal_table, [(stamp(row["created_at"]), row["symbol"], ACTIONS[row["action"]],
                                      SIGNALS.get(row["status"], row["status"]), row["reason"])
                                     for row in self.journal_signals])
        self.journal_trades = self.engine.list_trades(session, 200, symbol=symbol)
        set_rows(self.trade_table, [(stamp(row["opened_at"]), row["symbol"], ACTIONS[row["action"]],
                                     quote_fmt(row["entry_price"]), quote_fmt(row.get("exit_price")), fmt(row.get("pnl_net")),
                                     EXITS.get(row.get("close_reason"), "Открыта"),
                                     "Двойной щелчок" if row.get("post_trade_review") else "")
                                    for row in self.journal_trades])

    def _refresh_stats(self):
        self._fill_sessions(self.stats_session)
        data = self.engine.stats(self.stats_session.currentData())
        for key, field in self.metrics.items():
            value = data.get(key)
            if key in ("win_rate", "signal_coverage"):
                text = f"{fmt(value * 100, 1)}%" if value is not None else "—"
            elif key == "forecast_brier":
                text = fmt(value, 3)
            else:
                text = fmt(value, 0 if key in ("closed_trades", "gapped_trades", "latency_p95_ms", "forecasts_scored") else 2)
            field.setText(text)

    def _refresh_diagnostics(self, health, status):
        provider = status["provider"]
        result = [f"Рынок · {health['detail']}",
                  f"Источник решений · {provider.get('error') or provider.get('name', '—')}",
                  f"Архив · {health.get('archive_error') or ('Ведётся' if health.get('archive_enabled') else 'Выключен')}"]
        self.diagnostics.setText("\n".join(result))
        set_rows(self.logs, [(stamp(entry["created_at"]), entry["level"], entry["message"]) for entry in self.engine.logs()])

    def _perform(self, function, *args):
        try:
            function(*args)
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
        self.refresh()

    def _pause(self):
        if self.session:
            action = self.engine.resume_session if self.session["status"] == "PAUSED" else self.engine.pause_session
            self._perform(action, self.session["id"])

    def _confirm(self):
        if not self.decision:
            return
        signal = self.decision
        if signal.get("execution_profile") == LEVEL_HOLD_PROFILE:
            if not signal.get("limit_state"):
                self._perform(self.engine.confirm_entry, signal["id"])
            return
        if signal.get("execution_profile") == SERCRYPTO_PROFILE:
            description = (f"{signal['symbol']} · объём {fmt(signal['notional_usdt'])} USDT\n"
                           "Подтвердить виртуальный вход по текущей расчётной цене?")
            if QMessageBox.question(self, APP_NAME, description) == QMessageBox.StandardButton.Yes:
                self._perform(self.engine.confirm_entry, signal["id"])
            return
        value, accepted = QInputDialog.getText(self, "Виртуальный вход",
                                              f"Объём {fmt(signal.get('notional_usdt'))} USDT · "
                                              f"маржа {fmt(signal.get('margin_usdt'))} USDT · {signal['leverage']}×\n"
                                              "Цена исполнения в USDT. Пустое поле — текущая расчётная цена.")
        if accepted:
            self._perform(self.engine.confirm_entry, signal["id"], value.strip().replace(",", ".") or None)

    def _show_sercrypto_guide(self):
        if self.sercrypto_guide is None:
            self.sercrypto_guide = SerCryptoGuide(self.engine, self)
        signal = self.decision if self.decision and self.decision.get("execution_profile") == SERCRYPTO_PROFILE else None
        self.sercrypto_guide.present(signal)

    def _close_trade(self):
        trade = self.position
        if trade and QMessageBox.question(self, APP_NAME, "Закрыть виртуальную позицию по текущей котировке?") == QMessageBox.StandardButton.Yes:
            self._perform(self.engine.close_trade, trade["id"])

    def _details(self, decision):
        if not decision:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Подробности решения")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"{decision['symbol']} · {ACTIONS[decision['action']]}")
        details = [decision["reason"], decision.get("invalidation"), *decision.get("evidence", [])]
        if context := decision.get("knowledge_context"):
            if context.get("scenario_title"):
                details.append("Сценарий · " + context["scenario_title"])
            if context.get("example_ids"):
                details.append(f"Похожих эпизодов в истории Bybit · {len(context['example_ids'])}")
            if context.get("waiting_setups"):
                names = ", ".join(dict.fromkeys(item["strategy"] for item in context["waiting_setups"]))
                details.append(f"Ожидают цены входа · {names}")
        if prediction := decision.get("forecast"):
            outcome = {"UP": "рост", "DOWN": "снижение", "TIE": "цена та же", "NO_QUOTE": "нет котировки"}
            minutes = (prediction["target_at"] - prediction["observed_at"]) // 60_000
            details += [
                f"Прогноз через {minutes} минут · рост {prediction['probability_up']:.1%} · "
                f"снижение {prediction['probability_down']:.1%}",
                f"Ожидаемое движение · {prediction['expected_return_bps'] / 100:+.3f}%",
                f"Исход · {outcome.get(prediction.get('outcome'), 'ожидается')} · "
                f"ошибка Брайера {fmt(prediction.get('brier'), 3)}",
            ]
            model_reason = decision.get("forecast_reason")
            if model_reason and model_reason != decision["reason"]:
                details.append(model_reason)
            direction = prediction.get("model_direction")
            if direction in ("LONG", "SHORT"):
                details.append(f"Выбор модели · {ACTIONS[direction]}")
            if facts := decision.get("verified_facts"):
                details.append("Сверено со снимком · " + ", ".join(
                    f"{item['field']} = {item['value']}" for item in facts))
        dialog.setInformativeText("\n\n".join(item for item in details if item))
        dialog.setDetailedText(json.dumps(decision, ensure_ascii=False, indent=2))
        dialog.exec()

    def _trade_review(self, trade):
        review = trade.get("post_trade_review")
        if not review:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Разбор сделки")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"{trade['symbol']} · {ACTIONS[trade['action']]}")
        details = [review["explanation"]]
        for label, key in (("Что сработало", "worked"), ("Что разобрать", "review")):
            if review[key]:
                details.append(label + "\n" + "\n".join(item["text"] for item in review[key]))
        if review["facts"]["coverage_gap"]:
            details.append("Во время сделки был перерыв в котировках.")
        dialog.setInformativeText("\n\n".join(details))
        dialog.exec()

    def _save_report(self):
        session_id = self.journal_session.currentData() or (self.session and self.session["id"])
        if not session_id:
            QMessageBox.information(self, APP_NAME, "Пока нет сессий для отчёта.")
            return
        destination, _ = QFileDialog.getSaveFileName(self, "Сохранить отчёт", "отчёт-сессии.json", "JSON (*.json)")
        if destination:
            try:
                report = self.engine.session_report(session_id)
                Path(destination).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, APP_NAME, str(exc))

    def _toggle_notifications(self, enabled):
        self.preferences.setValue("notifications", enabled)
        if self.tray_enabled:
            self.tray.setVisible(enabled)

    def _bring_forward(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _notify(self, message):
        if self.sound.isChecked():
            QApplication.beep()
        if self.tray_enabled and self.notify_toggle.isChecked():
            self.tray.showMessage(APP_NAME, message)

    def _notify_events(self, trades, status):
        if status == "RUNNING":
            for signal in self.signals:
                quote = self.engine.execution_snapshot(signal["symbol"], signal.get("execution_profile"))
                if signal["id"] not in self.notified and self._usable(signal, quote):
                    self.notified.add(signal["id"])
                    self._notify(f"{signal['symbol']} · {ACTIONS[signal['action']]}")
        for trade in trades:
            if self.trade_status.get(trade["id"]) == "OPEN" and trade["status"] == "CLOSED":
                self._notify(f"{trade['symbol']} · Виртуальная позиция закрыта")
        self.trade_status = {trade["id"]: trade["status"] for trade in trades}


def main():
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--mode", choices=("replay", "bybit"), default="replay")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    args = parser.parse_args()
    app = QApplication([APP_NAME])
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    icon = QIcon(str(PROJECT / "assets" / "app-icon.png"))
    app.setWindowIcon(icon)
    app.setStyle("Fusion")
    app.setStyleSheet((PROJECT / "assets" / "desktop.qss").read_text(encoding="utf-8"))

    def launch_source(mode):
        command = ["-m", "terminal.desktop", "--mode", mode, "--data-dir", str(args.data_dir.resolve())]
        opened, _ = QProcess.startDetached(sys.executable, command, str(PROJECT))
        if not opened:
            QMessageBox.warning(None, APP_NAME, "Не удалось открыть окно с другим источником котировок.")

    try:
        socket_factory = None
        if args.mode == "bybit":
            from .desktop_socket import DesktopSocket
            socket_factory = DesktopSocket
        with running_terminal(args.data_dir, mode=args.mode,
                              socket_factory=socket_factory) as (market, engine):
            window = AssistantWindow(market, engine, icon, launch_source=launch_source)
            window.show()
            code = app.exec()
            window.timer.stop()
            window.tray.hide()
    except (RuntimeInUse, ImportError, OSError, ValueError, sqlite3.Error) as exc:
        QMessageBox.warning(None, APP_NAME, str(exc))
        return 1
    return code


if __name__ == "__main__":
    sys.exit(main())
