"""Shared formatting and widgets for the native terminal."""

from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHeaderView, QLabel, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout)


def fmt(value, decimals=2):
    return "—" if value is None else f"{value:,.{decimals}f}".replace(",", " ").replace(".", ",")


def quote_fmt(value):
    if value is None:
        return "—"
    full = fmt(value, 10).rstrip("0").rstrip(",")
    if 0 < abs(value) < 1:
        return full
    head, _, decimals = full.partition(",")
    return f"{head},{decimals.ljust(2, '0')}"


def countdown(ms):
    if ms is None:
        return "—"
    minutes, seconds = divmod(max(0, (ms + 999) // 1000), 60)
    return f"{minutes:02d}:{seconds:02d}"


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%d.%m %H:%M:%S") if ms else "—"


def label(text="", kind="", wrap=False):
    result = QLabel(text)
    result.setTextFormat(Qt.TextFormat.PlainText)
    result.setWordWrap(wrap)
    if kind:
        result.setObjectName(kind)
    return result


def button(text, action, *, kind="", toggle=False):
    result = QPushButton(text)
    result.setCheckable(toggle)
    if kind:
        result.setObjectName(kind)
    result.clicked.connect(action)
    return result


def panel():
    box = QFrame()
    box.setObjectName("card")
    layout = QVBoxLayout(box)
    layout.setContentsMargins(14, 12, 14, 12)
    return box, layout


def table(headers):
    result = QTableWidget(0, len(headers))
    result.setHorizontalHeaderLabels(headers)
    result.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    result.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    result.setAlternatingRowColors(True)
    result.verticalHeader().hide()
    result.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    return result


def set_rows(widget, rows):
    if getattr(widget, "previous_rows", None) == rows:
        return
    widget.previous_rows = rows
    widget.setRowCount(len(rows))
    for row, values in enumerate(rows):
        for column, value in enumerate(values):
            item = QTableWidgetItem(str(value))
            item.setToolTip(str(value))
            widget.setItem(row, column, item)


