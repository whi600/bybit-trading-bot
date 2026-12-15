"""Live SerCrypto ticket for manually transcribing a signal to Bybit."""

import re

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QGridLayout, QHBoxLayout, QLineEdit, QVBoxLayout

from .desktop_widgets import button, countdown, fmt, label, panel, quote_fmt

BYBIT_FUTURES = "https://www.bybit.com/trade/usdt/"
BYBIT_HELP = "https://www.bybit.com/en/help-center/article/Take-Profit-and-Stop-Loss"


class SerCryptoGuide(QDialog):
    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.signal_id = None
        self.symbol = None
        self.setWindowTitle("SerCrypto · как открыть сделку на Bybit")
        self.resize(630, 555)
        layout = QVBoxLayout(self)
        self.title = label("Бессрочный USDT-фьючерс", "section")
        layout.addWidget(self.title)
        layout.addWidget(label("BTC служит ориентиром. Для сделки нужен контракт из сигнала SerCrypto.",
                               "muted", wrap=True))

        ticket, content = panel()
        self.status = label("", "section", wrap=True)
        content.addWidget(self.status)
        self.estimate = label("", "muted", wrap=True)
        content.addWidget(self.estimate)
        fields = QGridLayout()
        fields.setColumnStretch(1, 1)
        self.values, self.copy_buttons = {}, {}
        for index, (key, title) in enumerate((("symbol", "Контракт"), ("quantity", "Количество монет"),
                                               ("take_profit", "Тейк-профит · TP"), ("stop_loss", "Стоп-лосс · SL"))):
            value = QLineEdit()
            value.setReadOnly(True)
            value.setAccessibleName(title)
            copy = button("Копировать", lambda _checked=False, key=key: self._copy(key))
            copy.setAccessibleName("Копировать " + title)
            fields.addWidget(label(title), index, 0)
            fields.addWidget(value, index, 1)
            fields.addWidget(copy, index, 2)
            self.values[key], self.copy_buttons[key] = value, copy
        content.addLayout(fields)
        self.open_contract = button("Открыть контракт на Bybit", self._open_contract, kind="primary")
        content.addWidget(self.open_contract)
        layout.addWidget(ticket)

        for step in (
            "1. В Bybit открой «Торговля → Фьючерсы». Проверь название контракта и плечо из плана.",
            "2. В заявке выбери «Рыночный» и ввод по количеству. Перенеси число монет из карточки.",
            "3. Включи TP/SL. Введи обе цены как цены срабатывания для всей позиции. "
            "Сверь контракт, направление «Купить / Лонг» и объём перед подтверждением в Bybit.",
            "4. После исполнения проверь TP/SL во вкладке «Позиции». В симуляторе через 30 минут "
            "действует выход в первый чистый плюс, через 90 минут — выход по времени.",
        ):
            layout.addWidget(label(step, wrap=True))
        links = QHBoxLayout()
        links.addWidget(button("Справка Bybit по TP/SL", lambda: QDesktopServices.openUrl(QUrl(BYBIT_HELP))))
        links.addStretch()
        links.addWidget(button("Закрыть", self.reject))
        layout.addLayout(links)
        self.timer = QTimer(self)
        self.timer.setInterval(600)
        self.timer.timeout.connect(self.refresh)
        self.finished.connect(self.timer.stop)
        self.refresh()

    def set_signal(self, signal):
        self.signal_id = signal["id"] if signal else None
        symbol = signal.get("symbol", "") if signal else ""
        self.symbol = symbol if re.fullmatch(r"[A-Z0-9]{1,32}USDT", symbol) else None
        self.title.setText(f"{self.symbol} · USDT Perpetual · Лонг" if self.symbol else "Бессрочный USDT-фьючерс")
        self.open_contract.setText(f"Открыть {self.symbol} на Bybit" if self.symbol else "Открыть контракт на Bybit")
        self.refresh()

    def present(self, signal):
        self.set_signal(signal)
        self.show()
        self.raise_()
        self.activateWindow()
        self.timer.start()

    def refresh(self):
        plan = None
        message = "Поля заполнятся при действующем сигнале SerCrypto."
        if self.signal_id and self.symbol:
            try:
                plan = self.engine.sercrypto_manual_plan(self.signal_id)
            except ValueError as error:
                message = str(error)
        self.open_contract.setEnabled(self.symbol is not None)
        if plan:
            message = "Вход доступен ещё " + countdown(plan["expires_at"] - plan["server_ts"])
            self.estimate.setText(f"Рыночный вход около {quote_fmt(plan['entry_low'])} USDT · "
                                  f"плечо {plan['leverage']}× · объём {fmt(plan['notional_usdt'])} USDT\n"
                                  f"Расчётная маржа {fmt(plan['margin_usdt'])} USDT · "
                                  f"потеря у стопа около {fmt(plan['risk_usdt'])} USDT")
        else:
            self.estimate.clear()
        self.status.setText(message)
        for key, field in self.values.items():
            text = (self.symbol or "") if key == "symbol" else plan[key] if plan else ""
            if field.text() != text:
                field.setText(text)
            self.copy_buttons[key].setEnabled(bool(text))

    def _copy(self, key):
        self.refresh()
        text = self.values[key].text()
        if text:
            QApplication.clipboard().setText(text)

    def _open_contract(self):
        if self.symbol:
            QDesktopServices.openUrl(QUrl(BYBIT_FUTURES + self.symbol))
