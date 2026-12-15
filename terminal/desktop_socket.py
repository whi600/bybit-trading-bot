"""Qt WebSocket transport for the desktop market worker."""

from collections import deque

from PySide6.QtCore import QEventLoop, QTimer, QUrl
from PySide6.QtNetwork import QAbstractSocket
from PySide6.QtWebSockets import QWebSocket


class DesktopSocket:
    """Adapt Qt's asynchronous socket to the market worker's bounded receive loop."""

    def __init__(self, url, *, timeout, suppress_origin=True):
        self.socket = QWebSocket()
        self.loop = QEventLoop()
        self.timer = QTimer()
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.loop.quit)
        self.inbox = deque()
        self.error = None
        self.timeout = timeout
        self.socket.setMaxAllowedIncomingMessageSize(2_000_000)
        self.socket.connected.connect(self.loop.quit)
        self.socket.disconnected.connect(self.loop.quit)
        self.socket.errorOccurred.connect(self._on_error)
        self.socket.textMessageReceived.connect(self._on_text)
        self.socket.open(QUrl(url))
        if not self.connected and self.error is None:
            self._wait()
        if not self.connected:
            message = self.error or "Bybit не завершил подключение WebSocket вовремя"
            self.socket.abort()
            raise ConnectionError(message)

    @property
    def connected(self):
        return self.socket.state() == QAbstractSocket.SocketState.ConnectedState

    def _on_error(self, error):
        self.error = self.socket.errorString()
        self.loop.quit()

    def _on_text(self, frame):
        self.inbox.append(frame)
        self.loop.quit()

    def _wait(self):
        self.timer.start(max(1, round(self.timeout * 1000)))
        try:
            self.loop.exec()
        finally:
            self.timer.stop()

    def settimeout(self, timeout):
        self.timeout = timeout

    def send(self, frame):
        if not self.connected or self.socket.sendTextMessage(frame) < 0:
            raise ConnectionError(self.error or "Нет подключения к WebSocket Bybit")

    def recv(self):
        if not self.inbox and self.connected:
            self._wait()
        if self.inbox:
            return self.inbox.popleft()
        if not self.connected or self.error:
            raise ConnectionError(self.error or "WebSocket Bybit отключён")
        raise TimeoutError("Нет новых сообщений WebSocket")

    def close(self, *, timeout=0):
        self.socket.abort()
