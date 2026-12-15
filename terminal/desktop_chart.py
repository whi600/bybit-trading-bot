"""Native interactive candlestick chart for the desktop window."""

from datetime import datetime
from math import ceil, log10

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

UP, DOWN = QColor("#55dcb5"), QColor("#f6809b")
MUTED, GRID = QColor("#a4afcc"), QColor("#2b3550")


class CandleChart(QWidget):
    candleChanged = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(270)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Свечной график")
        self.setMouseTracking(True)
        self.setToolTip("Прокрутка — масштаб. Перетаскивание или стрелки — история. Home — последние свечи.")
        self._candles = []
        self._count = 52
        self._offset = 0
        self._drag = None
        self._hover = None
        self._step = 1.0
        self.levels = {}

    def set_data(self, candles, levels):
        if self._offset and self._candles and candles and candles[-1]["time"] != self._candles[-1]["time"]:
            old_end = self._candles[max(0, len(self._candles) - self._offset - 1)]["time"]
            self._offset = sum(bar["time"] > old_end for bar in candles)
        self._candles, self.levels = candles, levels
        self.pan(0)

    def reset(self):
        self._count, self._offset, self._hover = 52, 0, None
        self.update()

    def zoom(self, factor):
        self._count = max(12, min(max(20, len(self._candles)), round(self._count * factor)))
        self.pan(0)

    def pan(self, steps):
        self._offset = max(0, min(max(0, len(self._candles) - self._count), self._offset + steps))
        self.update()

    def wheelEvent(self, event):
        self.zoom(.83 if event.angleDelta().y() > 0 else 1.2)
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag = (event.position().x(), self._offset)

    def mouseMoveEvent(self, event):
        self._hover = event.position()
        if self._drag:
            start, offset = self._drag
            self.pan(offset + round((self._hover.x() - start) / self._step) - self._offset)
        else:
            self.update()

    def mouseReleaseEvent(self, event):
        self._drag = None

    def leaveEvent(self, event):
        self._hover = None
        self.update()

    def mouseDoubleClickEvent(self, event):
        self.reset()

    def keyPressEvent(self, event):
        actions = {Qt.Key.Key_Left: lambda: self.pan(4), Qt.Key.Key_Right: lambda: self.pan(-4),
                   Qt.Key.Key_Plus: lambda: self.zoom(.83), Qt.Key.Key_Equal: lambda: self.zoom(.83),
                   Qt.Key.Key_Minus: lambda: self.zoom(1.2), Qt.Key.Key_Home: self.reset}
        action = actions.get(event.key())
        if action:
            action()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor("#151a2a"))
            painter.setFont(QFont("monospace", 9))
            if not self._candles:
                painter.setPen(MUTED)
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Ожидаем свечи")
                return
            end = len(self._candles) - self._offset
            candles = self._candles[max(0, end - self._count):end]
            if not candles:
                return
            frame = QRectF(9, 8, max(1, self.width() - 88), max(1, self.height() - 33))
            top = frame.top()
            price_height = frame.height() * .79
            self._step = frame.width() / len(candles)
            levels = {key: value for key, value in self.levels.items() if isinstance(value, (int, float))}
            prices = [bar[key] for bar in candles for key in ("high", "low")] + list(levels.values())
            low, high = min(prices), max(prices)
            amplitude = max(high - low, abs(high) * .0001, 1e-9)
            floor, ceiling = low - amplitude * .07, high + amplitude * .07
            precision = max(2, min(8, ceil(-log10((ceiling - floor) / 6)) + 1))
            y = lambda value: top + (ceiling - value) / (ceiling - floor) * price_height
            x = lambda index: frame.left() + (index + .5) * self._step
            volume_max = max([1, *(bar["volume"] for bar in candles)])

            for index in range(7):
                value = ceiling - (ceiling - floor) * index / 6
                height = y(value)
                painter.setPen(GRID)
                painter.drawLine(QPointF(frame.left(), height), QPointF(frame.right(), height))
                painter.setPen(MUTED)
                axis_label = f"{value:,.{precision}f}".replace(",", " ").replace(".", ",")
                painter.drawText(QPointF(frame.right() + 6, height + 4), axis_label)
            mark_step = max(1, len(candles) // max(2, int(frame.width()) // 105))
            for index in range(0, len(candles), mark_step):
                center = x(index)
                painter.setPen(GRID)
                painter.drawLine(QPointF(center, top), QPointF(center, frame.bottom()))
                painter.setPen(MUTED)
                stamp = datetime.fromtimestamp(candles[index]["time"] / 1000).strftime("%H:%M")
                painter.drawText(QPointF(max(3, center - 15), frame.bottom() + 17), stamp)
            self._draw_candles(painter, frame, candles, x, y, volume_max)
            for key, name, color in (("stop", "Стоп", DOWN), ("target", "Цель", UP), ("entry", "Вход", QColor("#b6a2ff"))):
                if key in levels:
                    height = y(levels[key])
                    painter.setPen(QPen(color, 1, Qt.PenStyle.DashLine))
                    painter.drawLine(QPointF(frame.left(), height), QPointF(frame.right(), height))
                    painter.setPen(color)
                    painter.drawText(QPointF(frame.left() + 5, height - 4), name)
            index = len(candles) - 1
            if self._hover and frame.contains(self._hover):
                index = min(index, int((self._hover.x() - frame.left()) / self._step))
                painter.setPen(QPen(MUTED, 1, Qt.PenStyle.DotLine))
                painter.drawLine(QPointF(x(index), top), QPointF(x(index), frame.bottom()))
                painter.drawLine(QPointF(frame.left(), self._hover.y()), QPointF(frame.right(), self._hover.y()))
        self.candleChanged.emit(candles[index])

    def _draw_candles(self, painter, frame, candles, x, y, volume_max):
        width = max(2, min(13, self._step * .64))
        for index, candle in enumerate(candles):
            color = UP if candle["close"] >= candle["open"] else DOWN
            center = x(index)
            painter.setPen(color)
            painter.drawLine(QPointF(center, y(candle["high"])), QPointF(center, y(candle["low"])))
            high, low = sorted((y(candle["open"]), y(candle["close"])))
            painter.fillRect(QRectF(center - width / 2, high, width, max(1, low - high)), color)
            volume_height = candle["volume"] / volume_max * frame.height() * .17
            volume_color = QColor(color)
            volume_color.setAlpha(93)
            painter.fillRect(QRectF(center - width / 2, frame.bottom() - volume_height, width, volume_height), volume_color)
