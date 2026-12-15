"""Native workspace for viewing the live market and placing paper orders."""

from decimal import Decimal, ROUND_DOWN
from math import isfinite

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QHBoxLayout,
                               QLineEdit, QScrollArea, QTabWidget, QVBoxLayout, QWidget)

from .desktop_chart import CandleChart
from .desktop_widgets import button, fmt, label, panel, quote_fmt, set_rows, stamp, table
from .market import INTERVALS, market_symbols

BUY = "#63d5ba"
SELL = "#ff849d"
SIDE = {"LONG": "Лонг", "SHORT": "Шорт"}
TYPES = {"MARKET": "Рыночный", "LIMIT": "Лимитный", "CONDITIONAL": "Условный"}
ORDER_STATES = {"NEW": "Ожидает", "TRIGGERED": "Сработал", "FILLED": "Исполнен",
                "REJECTED": "Отклонён", "CANCELLED": "Отменён"}
EXIT_REASON = {"TP": "Цель", "SL": "Стоп", "MANUAL": "Вручную", "TIME": "Таймер",
               "SETUP_FAILED": "Сценарий сорвался", "BUFFERED_TRAIL": "Защита прибыли",
               "NET_PROFIT": "Чистый плюс", "NET_PROFIT_30M": "Чистый плюс после 30 мин",
               "NO_QUOTE": "Нет котировки", "LIQUIDATION": "Расчётная ликвидация"}


def _choice(values):
    control = QComboBox()
    for key, title in values:
        control.addItem(title, key)
    return control


def _field(placeholder):
    control = QLineEdit()
    control.setPlaceholderText(placeholder)
    control.setAlignment(Qt.AlignmentFlag.AlignRight)
    return control


def _text(field):
    return field.text().strip().replace(",", ".") or None


def _tint(widget, column, colors):
    for row, color in enumerate(colors):
        if item := widget.item(row, column):
            item.setForeground(QColor(color))

def _selection(widget, rows):
    index = widget.currentRow()
    return rows[index]["id"] if 0 <= index < len(rows) else None


def _restore_selection(widget, rows, selected):
    if selected is None or _selection(widget, rows) == selected:
        return
    index = next((offset for offset, row in enumerate(rows) if row["id"] == selected), -1)
    if index < 0:
        widget.setCurrentCell(-1, -1)
        widget.clearSelection()
    else:
        widget.selectRow(index)


class TradingPage(QScrollArea):
    def __init__(self, market, engine, on_signal_page):
        super().__init__()
        self.setObjectName("tradingPage")
        self.setWidgetResizable(True)
        self.market, self.engine = market, engine
        self.paper = engine.paper
        self.positions, self.open_orders = [], []
        self.quote = {}
        self.clock = 0
        self.on_signal_page = on_signal_page
        self.last_ledger_at = 0
        body = QWidget()
        body.setObjectName("tradingBody")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 15, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(self._market_bar())
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(self._chart(), 5)
        row.addWidget(self._depth(), 2)
        row.addWidget(self._ticket(), 2)
        layout.addLayout(row, 1)
        layout.addWidget(self._ledger())
        self.setWidget(body)
        self._order_fields()

    @property
    def symbol(self):
        return self.contract.currentData()

    def _market_bar(self):
        box, layout = panel()
        row = QHBoxLayout()
        row.setSpacing(14)
        self.contract = _choice((symbol, symbol) for symbol in market_symbols(self.market.health()["source"]))
        self.contract.currentIndexChanged.connect(self._switch_contract)
        row.addWidget(self.contract)
        row.addWidget(label("Бессрочный USDT", "muted"))
        self.live_price = label("—", "price")
        row.addWidget(self.live_price)
        row.addStretch()
        self.market_status = label("Подключение", "muted")
        row.addWidget(self.market_status)
        row.addWidget(button("Ассистент", self.on_signal_page))
        layout.addLayout(row)

        metrics = QGridLayout()
        metrics.setVerticalSpacing(1)
        fields = (("mark_price", "Mark"), ("index_price", "Индекс"), ("change_24h", "Изм. 24ч"),
                  ("high_24h", "Макс. 24ч"), ("low_24h", "Мин. 24ч"), ("volume_24h", "Объём 24ч"),
                  ("turnover_24h", "Оборот 24ч, USDT"), ("open_interest_value", "Открытый интерес, USDT"),
                  ("funding_rate", "Funding / отсчёт"))
        self.metrics = {}
        for column, (name, title) in enumerate(fields):
            metrics.addWidget(label(title, "muted"), 0, column)
            value = label("—", "quoteNumber")
            metrics.addWidget(value, 1, column)
            self.metrics[name] = value
        layout.addLayout(metrics)
        return box

    def _chart(self):
        box, layout = panel()
        box.setMinimumWidth(305)
        row = QHBoxLayout()
        self.interval = _choice((period, "1ч" if period == "60" else f"{period}м") for period in INTERVALS)
        self.interval.currentIndexChanged.connect(self._reset_chart)
        row.addWidget(self.interval)
        self.ohlc = label("Свечи и объём", "muted")
        row.addWidget(self.ohlc, 1)
        row.addWidget(button("−", lambda: self.chart.zoom(1.2)))
        row.addWidget(button("+", lambda: self.chart.zoom(.83)))
        row.addWidget(button("Сброс", lambda: self.chart.reset()))
        layout.addLayout(row)
        self.chart = CandleChart()
        self.chart.candleChanged.connect(self._show_candle)
        layout.addWidget(self.chart, 1)
        return box

    def _depth(self):
        box, layout = panel()
        box.setMinimumWidth(220)
        tabs = QTabWidget()
        book = QWidget()
        column = QVBoxLayout(book)
        column.setContentsMargins(0, 5, 0, 0)
        self.asks = table(("Цена", "Кол-во", "Сумма"))
        self.bids = table(("Цена", "Кол-во", "Сумма"))
        for widget in (self.asks, self.bids):
            widget.setObjectName("depthTable")
            widget.verticalHeader().setDefaultSectionSize(20)
            widget.setFixedHeight(146)
            widget.cellClicked.connect(lambda row, _, source=widget: self._pick_price(source, row))
        column.addWidget(self.asks)
        self.spread = label("Спред —", "muted")
        column.addWidget(self.spread)
        column.addWidget(self.bids)
        tabs.addTab(book, "Стакан")
        self.tape = table(("Время", "Цена", "Кол-во"))
        self.tape.setObjectName("depthTable")
        tabs.addTab(self.tape, "Сделки")
        layout.addWidget(tabs)
        return box

    def _ticket(self):
        box, layout = panel()
        box.setMinimumWidth(245)
        box.setMaximumWidth(322)
        layout.addWidget(label("Виртуальный ордер", "section"))
        self.kind = _choice(TYPES.items())
        layout.addWidget(self.kind)
        self.kind.currentIndexChanged.connect(self._order_fields)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.trigger = _field("Цена срабатывания")
        self.trigger_by = _choice((("LAST", "Последняя цена"), ("MARK", "Mark"), ("INDEX", "Индекс")))
        self.limit_price = _field("Цена ордера")
        self.amount = _field("Сумма или количество")
        self.suggest_amount = True
        self.amount.textEdited.connect(lambda value: setattr(self, "suggest_amount", not value.strip()))
        self.units = _choice((("USDT", "USDT"), ("COIN", "Монеты")))
        self.leverage = _choice((value, f"{value}×") for value in (1, 2, 3, 5, 10, 20))
        self.apply_leverage(self.engine.leverage)
        self.stop = _field("Необязательно")
        self.target = _field("Необязательно")
        form.addRow("По цене", self.trigger_by)
        form.addRow("Триггер", self.trigger)
        form.addRow("Лимит", self.limit_price)
        size = QHBoxLayout()
        size.addWidget(self.amount, 2)
        size.addWidget(self.units, 1)
        form.addRow("Размер", size)
        form.addRow("Плечо", self.leverage)
        form.addRow("Стоп", self.stop)
        form.addRow("Цель", self.target)
        self.order_form = form
        layout.addLayout(form)

        self.wallet_text = label("Доступно —", "muted", wrap=True)
        layout.addWidget(self.wallet_text)
        self.margin_estimate = label("Расчётная маржа —", "muted")
        layout.addWidget(self.margin_estimate)
        for field in (self.amount, self.limit_price, self.trigger):
            field.textChanged.connect(self._estimate_margin)
        for field in (self.units, self.leverage):
            field.currentIndexChanged.connect(self._estimate_margin)
        row = QHBoxLayout()
        self.long = button("Лонг", lambda: self._submit("LONG"), kind="longOrder")
        self.short = button("Шорт", lambda: self._submit("SHORT"), kind="shortOrder")
        row.addWidget(self.long)
        row.addWidget(self.short)
        layout.addLayout(row)
        self.notice = label("", "orderNotice", wrap=True)
        self.notice.hide()
        layout.addWidget(self.notice)
        layout.addStretch()
        return box

    def apply_leverage(self, leverage):
        index = self.leverage.findData(leverage)
        if index < 0:
            self.leverage.addItem(f"{leverage}×", leverage)
            index = self.leverage.count() - 1
        self.leverage.setCurrentIndex(index)

    def _ledger(self):
        box, layout = panel()
        self.tabs = QTabWidget()
        self.positions_table = table(("Контракт", "Сторона", "Объём", "Вход", "Mark", "Плечо", "TP / SL", "P&L / ROI"))
        self.open_table = table(("Время", "Контракт", "Сторона", "Тип", "Размер", "Лимит", "Триггер", "Статус"))
        self.order_history = table(("Время", "Контракт", "Сторона", "Тип", "Размер", "Цена входа", "Статус"))
        self.closed_table = table(("Закрыта", "Контракт", "Сторона", "Вход", "Выход", "Комиссия", "Итог, USDT", "Причина"))
        self.tabs.addTab(self.positions_table, "Позиции")
        self.tabs.addTab(self.open_table, "Открытые ордера")
        self.tabs.addTab(self.order_history, "История ордеров")
        self.tabs.addTab(self.closed_table, "Закрытый P&&L")
        self.tabs.currentChanged.connect(self._ledger_actions)
        self.tabs.setMinimumHeight(150)
        self.tabs.setMaximumHeight(178)
        row = QHBoxLayout()
        self.balance = label("Виртуальные USDT", "muted")
        row.addWidget(self.balance, 1)
        self.edit_order = button("Изменить TP / SL", self._edit_exits)
        self.close_position = button("Закрыть по рынку", self._close_position)
        self.cancel_order = button("Отменить ордер", self._cancel_order)
        for control in (self.edit_order, self.close_position, self.cancel_order):
            row.addWidget(control)
        layout.addLayout(row)
        layout.addWidget(self.tabs)
        for control in (self.positions_table, self.open_table):
            control.itemSelectionChanged.connect(self._ledger_actions)
        self._ledger_actions()
        return box

    def _ledger_actions(self, _=None):
        index = self.tabs.currentIndex()
        selected_position = 0 <= self.positions_table.currentRow() < len(self.positions)
        for control in (self.edit_order, self.close_position):
            control.setVisible(index == 0)
            control.setEnabled(selected_position)
        self.cancel_order.setVisible(index == 1)
        self.cancel_order.setEnabled(0 <= self.open_table.currentRow() < len(self.open_orders))

    def _order_fields(self, _=None):
        kind = self.kind.currentData()
        for field in (self.trigger, self.trigger_by):
            self.order_form.setRowVisible(field, kind == "CONDITIONAL")
        self.order_form.setRowVisible(self.limit_price, kind != "MARKET")
        self.limit_price.setPlaceholderText("Пусто = по рынку" if kind == "CONDITIONAL" else "Цена ордера")
        self._estimate_margin()

    def _estimate_margin(self, _=None):
        estimate = None
        try:
            amount = float(_text(self.amount) or 0)
            kind = self.kind.currentData()
            reference = _text(self.limit_price) if kind != "MARKET" else None
            if kind == "CONDITIONAL":
                reference = reference or _text(self.trigger)
            if self.units.currentData() == "COIN":
                amount *= float(reference or self.quote.get("price") or 0)
            if isfinite(amount) and amount > 0:
                estimate = amount / self.leverage.currentData()
        except ValueError:
            pass
        self.margin_estimate.setText(f"Расчётная маржа {fmt(estimate)} USDT")

    def _show_candle(self, candle):
        self.ohlc.setText("  ".join(f"{name} {quote_fmt(candle[key])}" for name, key in
                                  (("О", "open"), ("В", "high"), ("Н", "low"), ("З", "close"))))

    def _reset_chart(self, _=None):
        self.chart.reset()
        self.ohlc.setText("Свечи и объём")
        self.refresh(self.clock, force=True)

    def _switch_contract(self, _=None):
        for field in (self.limit_price, self.trigger, self.stop, self.target):
            field.clear()
        self.notice.hide()
        self._reset_chart()

    def prepare_signal(self, signal):
        index = self.contract.findData(signal["symbol"])
        if index < 0:
            return False
        self.contract.setCurrentIndex(index)
        values = signal.get("copy_values") or {}
        if all(values.get(key) for key in ("entry", "quantity", "stop", "target")):
            market = signal.get("entry_kind") == "MARKET"
            self.kind.setCurrentIndex(self.kind.findData("MARKET" if market else "LIMIT"))
            self.units.setCurrentIndex(self.units.findData("COIN"))
            self.apply_leverage(signal["leverage"])
            self.suggest_amount = False
            self.amount.setText(values["quantity"])
            self.limit_price.setText("" if market else values["entry"])
            self.stop.setText(values["stop"])
            self.target.setText(values["target"])
            kind = "рыночный" if market else "лимитный"
            self._message(f"Подготовлен {kind} вход · {signal['symbol']} {signal['action']}")
        return True

    def _pick_price(self, table_widget, row):
        item = table_widget.item(row, 0)
        if item and (value := item.data(Qt.ItemDataRole.UserRole)) is not None:
            if self.kind.currentData() == "MARKET":
                self.kind.setCurrentIndex(self.kind.findData("LIMIT"))
            self.limit_price.setText(str(value))

    def _message(self, text, error=False):
        self.notice.setText(text)
        self.notice.setStyleSheet(f"color: {SELL if error else BUY};")
        self.notice.show()

    def _submit(self, side):
        try:
            order = self.paper.place(self.symbol, side, self.kind.currentData(), _text(self.amount), self.leverage.currentData(),
                                     size_mode=self.units.currentData(), limit_price=_text(self.limit_price),
                                     trigger_price=_text(self.trigger), trigger_by=self.trigger_by.currentData(),
                                     stop_loss=_text(self.stop), take_profit=_text(self.target))
        except ValueError as exc:
            self._message(str(exc), True)
        else:
            self._message(order["reason"] or ORDER_STATES[order["status"]], order["status"] == "REJECTED")
        self.refresh(self.clock, force=True)

    def _run(self, action, *args):
        try:
            action(*args)
        except ValueError as exc:
            self._message(str(exc), True)
        else:
            self._message("Готово")
        self.refresh(self.clock, force=True)

    def _close_position(self):
        index = self.positions_table.currentRow()
        if 0 <= index < len(self.positions):
            self._run(self.engine.close_trade, self.positions[index]["id"])

    def _cancel_order(self):
        index = self.open_table.currentRow()
        if 0 <= index < len(self.open_orders):
            self._run(self.paper.cancel, self.open_orders[index]["id"])

    def _edit_exits(self):
        index = self.positions_table.currentRow()
        if not 0 <= index < len(self.positions):
            return
        trade = self.positions[index]
        dialog = QDialog(self)
        dialog.setWindowTitle(f"TP / SL · {trade['symbol']}")
        layout = QFormLayout(dialog)
        stop, target = _field("Без стопа"), _field("Без цели")
        for widget, key in ((stop, "stop_loss"), (target, "take_profit")):
            if trade[key] is not None:
                widget.setText(str(trade[key]))
        layout.addRow("Стоп", stop)
        layout.addRow("Цель", target)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        layout.addRow(controls)
        if dialog.exec():
            self._run(self.paper.update_exits, trade["id"], _text(stop), _text(target))

    def _render_depth(self, levels, widget, color, *, reverse=False):
        rows = []
        total = 0
        for price, amount in levels:
            total += amount
            rows.append((quote_fmt(price), fmt(amount, 3), fmt(total, 3)))
        if reverse:
            rows.reverse()
            levels = levels[::-1]
        set_rows(widget, rows)
        for index, (value, _) in enumerate(levels):
            cell = widget.item(index, 0)
            cell.setForeground(QColor(color))
            cell.setData(Qt.ItemDataRole.UserRole, value)

    def _refresh_wallet(self):
        account = self.paper.wallet()
        self.wallet_text.setText(f"Доступно {fmt(account['available'])} USDT")
        self.balance.setText(f"Баланс {fmt(account['balance'])} · Маржа {fmt(account['margin'])}"
                             f" · Резерв {fmt(account['reserved'])} USDT")
        if self.suggest_amount and self.units.currentData() == "USDT":
            used_per_usdt = self.paper._capital_required(Decimal(1), self.leverage.currentData())
            funds = max(Decimal(0), Decimal(str(account["available"])))
            estimated = funds / used_per_usdt / (1 + self.engine.risk.slippage_rate)
            suggested = str(estimated.quantize(Decimal("0.01"), rounding=ROUND_DOWN)) if funds else ""
            if self.amount.text() != suggested:
                self.amount.setText(suggested)

    def refresh(self, now, *, force=False):
        self.clock = now
        symbol = self.symbol
        quote = self.market.snapshot(symbol)
        self.quote = quote
        self._estimate_margin()
        self.live_price.setText(quote_fmt(quote.get("price")))
        fresh = quote.get("fresh", False)
        self.market_status.setText("Котировки актуальны" if fresh else "Ожидаем свежие котировки")
        for key, display in self.metrics.items():
            value = quote.get(key)
            if key == "change_24h" and value is not None:
                text = f"{value * 100:+.2f}%"
            elif key == "funding_rate" and value is not None:
                next_at = quote.get("next_funding_at_ms")
                text = f"{value * 100:+.4f}%"
                if next_at:
                    seconds = max(0, (int(next_at) - now) // 1000)
                    hours, remainder = divmod(seconds, 3600)
                    minutes, seconds = divmod(remainder, 60)
                    text += f"  {hours:02}:{minutes:02}:{seconds:02}"
            elif key in ("mark_price", "index_price", "high_24h", "low_24h"):
                text = quote_fmt(value)
            else:
                text = fmt(value)
            display.setText(text)
        self.long.setEnabled(fresh)
        self.short.setEnabled(fresh)
        book = self.market.order_book(symbol, limit=6)
        self._render_depth(book["asks"], self.asks, SELL, reverse=True)
        self._render_depth(book["bids"], self.bids, BUY)
        self.spread.setText(f"Спред {quote_fmt(quote.get('spread'))} USDT")
        trades = list(reversed(self.market.recent_trades(symbol, limit=22)))
        set_rows(self.tape, [(stamp(t["time"]).split()[-1], quote_fmt(t["price"]), fmt(t["quantity"], 4)) for t in trades])
        _tint(self.tape, 1, [BUY if t["side"] == "Buy" else SELL for t in trades])
        if now - self.last_ledger_at > 1000 or force:
            self._refresh_ledger()
            self.last_ledger_at = now
        levels = next((t for t in self.positions if t["symbol"] == symbol), {})
        candle_levels = {"entry": levels.get("entry_price"), "stop": levels.get("stop_loss"),
                         "target": levels.get("take_profit")}
        if not levels:
            queued = next((o["limit_price"] or o["trigger_price"] for o in self.open_orders if o["symbol"] == symbol), None)
            candle_levels["entry"] = queued
        self.chart.set_data(self.market.candles(symbol, self.interval.currentData(), 160), candle_levels)

    def _refresh_ledger(self):
        selected_position = _selection(self.positions_table, self.positions)
        selected_order = _selection(self.open_table, self.open_orders)
        trades = self.engine.list_trades(limit=150)
        orders = self.paper.orders(limit=150)
        self.positions = [trade for trade in trades if trade["status"] == "OPEN"]
        self.open_orders = self.paper.open_orders()
        rows, colors = [], []
        for trade in self.positions:
            quote = self.engine.execution_snapshot(trade["symbol"], trade.get("execution_profile"))
            mark = quote.get("mark_price")
            pnl = None if mark is None else (mark - trade["entry_price"]) * trade["quantity"] * (
                1 if trade["action"] == "LONG" else -1)
            roi = pnl / trade["margin"] * 100 if pnl is not None and trade["margin"] else None
            rows.append((trade["symbol"], SIDE[trade["action"]], fmt(trade["quantity"], 4), quote_fmt(trade["entry_price"]),
                         quote_fmt(mark), f"{trade['leverage']}×",
                         f"{quote_fmt(trade['take_profit'])} / {quote_fmt(trade['stop_loss'])}",
                         f"{fmt(pnl)} / {fmt(roi)}%"))
            colors.append(BUY if pnl is not None and pnl >= 0 else SELL if pnl is not None else "#a4afcc")
        set_rows(self.positions_table, rows)
        _restore_selection(self.positions_table, self.positions, selected_position)
        _tint(self.positions_table, 7, colors)
        set_rows(self.open_table, [(stamp(o["created_at"]), o["symbol"], SIDE[o["action"]], TYPES[o["kind"]],
                                    fmt(o["quantity"], 4), quote_fmt(o["limit_price"]), quote_fmt(o["trigger_price"]),
                                    ORDER_STATES[o["status"]]) for o in self.open_orders])
        _restore_selection(self.open_table, self.open_orders, selected_order)
        set_rows(self.order_history, [(stamp(o["updated_at"]), o["symbol"], SIDE[o["action"]], TYPES[o["kind"]],
                                       fmt(o["quantity"], 4), quote_fmt(o["fill_price"]), ORDER_STATES[o["status"]])
                                      for o in orders])
        for index, order in enumerate(orders):
            if order["reason"]:
                self.order_history.item(index, 6).setToolTip(order["reason"])
        closed = [trade for trade in trades if trade["status"] == "CLOSED"]
        closed.sort(key=lambda trade: trade["closed_at"] or 0, reverse=True)
        set_rows(self.closed_table, [(stamp(t["closed_at"]), t["symbol"], SIDE[t["action"]], quote_fmt(t["entry_price"]),
                                      quote_fmt(t.get("exit_price")), fmt(t.get("fees")), fmt(t.get("pnl_net")),
                                      EXIT_REASON.get(t.get("close_reason"), "—")) for t in closed])
        _tint(self.closed_table, 6, [BUY if (t.get("pnl_net") or 0) >= 0 else SELL for t in closed])
        self._refresh_wallet()
        self._ledger_actions()
