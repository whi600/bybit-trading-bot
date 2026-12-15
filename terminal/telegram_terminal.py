"""Chat interface for the existing paper engine, with deliberate confirmation of changes."""

from dataclasses import dataclass
from datetime import UTC, datetime
import io
import json
from pathlib import Path
from secrets import token_urlsafe
from time import time

from .engine import SYMBOLS, TIMED_PROFILES, price
from .level_hold import PROFIT_EXIT_DELAY_MS
from .market import market_symbols
from .trade_ticket import copy_values

MINUTES = ("1", "5", "15", "60")
TITLES = {"RUNNING": "идёт", "PAUSED": "на паузе", "DEGRADED": "ограничена",
          "STOPPED": "завершена", "IDLE": "ещё не запущена"}
EXITS = {"SL": "стоп", "TP": "цель", "TIME": "по времени", "MANUAL": "вручную",
         "NET_PROFIT_30M": "чистый плюс после 30 минут",
         "NO_QUOTE": "нет котировки", "SETUP_FAILED": "сценарий сорвался",
         "BUFFERED_TRAIL": "защита прибыли"}
EXIT_SIGNALS = {
    "NET_PROFIT_30M": "Прошло не меньше 30 минут. Расчётный итог после комиссий и проскальзывания положительный.",
    "SL": "Сработал стоп.",
    "TP": "Исполнилась цель в симуляторе.",
    "TIME": "Закончилось время удержания.",
}
EXIT_ALERT_MAX_AGE_MS = 30_000
MENU = (
    (("Статус", "v:status"), ("График", "v:charts")),
    (("Сигналы", "v:signals"), ("Позиции", "v:positions")),
    (("Ордеры", "v:orders"), ("Сессия", "v:session")),
    (("Баланс", "v:balance"), ("Журнал", "v:history")),
    (("Статистика", "v:stats"), ("Онлайн-тесты", "v:tests")),
)
BACK = (("Меню", "v:menu"),)


@dataclass
class Reply:
    text: str
    buttons: tuple = ()
    photo: bytes | None = None
    web_app: str = ""
    copy_buttons: tuple = ()
    link_buttons: tuple = ()

    def markup(self):
        if not self.buttons and not self.copy_buttons and not self.web_app and not self.link_buttons:
            return None
        rows = [[{"text": title, "url": url} for title, url in row] for row in self.link_buttons]
        rows.extend([{"text": title, "callback_data": data} for title, data in row] for row in self.buttons)
        rows.extend([{"text": title, "copy_text": {"text": value}}
                     for title, value in row if 1 <= len(value) <= 256] for row in self.copy_buttons)
        if self.web_app:
            rows.append([{"text": "Открыть терминал", "web_app": {"url": self.web_app}}])
        return {"inline_keyboard": [row for row in rows if row]}


def shown(value, decimals=2, *, signed=False):
    if value is None:
        return "—"
    return format(value, f"{'+' if signed else ''},.{decimals}f").replace(",", " ").replace(".", ",")


def stamp(at):
    return datetime.fromtimestamp(at / 1_000).astimezone().strftime("%d.%m %H:%M") if at else "—"


def signal_reply(signal, web_app=""):
    ticket = signal.get("copy_values") or copy_values(signal)
    long = signal["action"] == "LONG"
    direction = "🟢 ЛОНГ · покупка" if long else "🔴 ШОРТ · продажа"
    expires = datetime.fromtimestamp(signal["expires_at"]/1000).strftime("%H:%M:%S")
    passive = signal.get("entry_kind") == "POST_ONLY"
    market = signal.get("entry_kind") == "MARKET"
    stage = {"QUEUED": "Вход подтверждён", "RESTING": "Лимит выставлен"}.get(
        signal.get("limit_state"), "План лимитного входа" if passive else "Вход по рынку" if market else "План входа")
    lines = [f"{direction} · {signal['symbol']}", f"{stage} · до {expires}", ""]
    for label, key in (("📍 Лимит" if passive else "📍 Оценка входа" if market else "📍 Вход", "entry_range"),
                       ("🪙 Количество", "quantity"), ("🛑 Стоп", "stop"), ("🎯 Цель", "target")):
        if value := ticket.get(key):
            lines.append(f"{label}  {value}")
    if signal.get("leverage") and signal.get("margin_usdt") is not None:
        lines.append(f"Плечо {signal['leverage']}× · маржа {shown(signal['margin_usdt'])} USDT")
    if cost := signal.get("cost_preview"):
        lines.append(f"Чистыми на цели {shown(cost['net_at_target_usdt'], 3, signed=True)} USDT · "
                     f"на стопе {shown(-cost['loss_at_stop_usdt'], 3, signed=True)} USDT")
    if passive and signal.get("limit_state") != "RESTING":
        lines.extend(("", "Цены на момент сигнала. Актуальный лимит симулятора — в терминале."))
    lines.extend(("", signal["reason"]))
    buttons = ((("📋 Цена", ticket.get("entry", "")), ("📋 Кол-во", ticket.get("quantity", ""))),
               (("📋 Стоп", ticket.get("stop", "")), ("📋 Цель", ticket.get("target", ""))),
               (("Копировать план", ticket.get("plan", "")),))
    return Reply("\n".join(lines), web_app=web_app, copy_buttons=buttons)


def exit_reply(trade, now, web_app=""):
    reason = EXIT_SIGNALS.get(trade.get("close_reason"))
    quote_at = trade.get("exit_quote_at") or trade.get("closed_at")
    timed = trade.get("execution_profile") in TIMED_PROFILES or trade.get("order_id")
    matched = timed and trade.get("source", "bybit") == "bybit" and reason and quote_at and trade.get("exit_price")
    if matched and -2_000 <= now*1000 - quote_at <= EXIT_ALERT_MAX_AGE_MS:
        direction = "ЛОНГ" if trade["action"] == "LONG" else "ШОРТ"
        timestamp = datetime.fromtimestamp(quote_at/1000, UTC).strftime("%H:%M:%S UTC")
        exit_price = shown(trade["exit_price"], 8).rstrip("0").rstrip(",")
        return Reply(
            "\n".join((
                f"🔔 Сигнал на выход · {trade['symbol']} · {direction}",
                reason,
                "Если эта позиция открыта на Bybit, закрой её вручную.",
                "",
                f"Расчёт симулятора · {shown(trade.get('pnl_net'), 6, signed=True)} USDT",
                f"Ориентир выхода · {exit_price} USDT · {timestamp}",
            )),
            web_app=web_app,
        )
    if timed and trade.get("close_reason") == "NO_QUOTE":
        return Reply(f"Виртуальная позиция {trade['symbol']} {trade['action']} завершена без расчёта. "
                     "Не хватило свежих данных для цены выхода. Результат неизвестен.")
    review = (trade.get("post_trade_review") or {}).get("explanation", "")
    heading = "Виртуальная сделка закрыта"
    if matched:
        heading += " · уведомление с задержкой"
    return Reply(f"{heading} · {trade['symbol']} {trade['action']}\n"
                 f"Чистый итог {shown(trade.get('pnl_net'), 4, signed=True)} USDT\n"
                 f"Комиссии {shown(trade.get('fees'), 4)} USDT\n{review}".strip())


def chart_image(symbol, interval, rows):
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (1080, 570), "#101821")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 19)
        headline = ImageFont.truetype("DejaVuSans.ttf", 28)
    except OSError:
        font = headline = ImageFont.load_default()
    draw.text((24, 17), f"{symbol}  ·  {interval}m", "#f0f4f9", font=headline)
    high, low = max(row["high"] for row in rows), min(row["low"] for row in rows)
    span = max(high - low, high * 0.0001)
    inset = span * 0.08
    top, bottom, left, right = 75, 435, 25, 943
    def y(price_value):
        return top + (high + inset - price_value) * (bottom - top) / (span + 2 * inset)
    for index in range(6):
        line = top + (bottom - top) * index / 5
        value = high + inset - (span + 2 * inset) * index / 5
        draw.line((left, line, right, line), fill="#253647")
        draw.text((right + 9, line - 9), f"{value:.7g}", "#acbaca", font=font)
    step = (right - left) / len(rows)
    width = max(2, step * 0.6)
    volume = max(1, max(row["volume"] for row in rows))
    for index, row in enumerate(rows):
        x = left + (index + 0.5) * step
        color = "#41d8ad" if row["close"] >= row["open"] else "#f17782"
        draw.line((x, y(row["high"]), x, y(row["low"])), fill=color, width=2)
        body = sorted((y(row["open"]), y(row["close"])))
        draw.rectangle((x - width / 2, body[0], x + width / 2, max(body[0] + 2, body[1])), fill=color)
        draw.rectangle((x - width / 2, 525 - row["volume"] / volume * 72, x + width / 2, 525), fill=color)
    draw.text((left, 537), stamp(rows[0]["time"]), "#acbaca", font=font)
    draw.text((right - 118, 537), stamp(rows[-1]["time"]), "#acbaca", font=font)
    stream = io.BytesIO()
    img.save(stream, format="PNG")
    return stream.getvalue()


class ChatTerminal:
    def __init__(self, engine, market, report_root, *, clock=time):
        self.engine = engine
        self.market = market
        self.report_root = Path(report_root)
        self.clock = clock
        self.pending = {}

    def handle(self, command, args=()):
        try:
            view = getattr(self, f"view_{command}", None) if command in {
                "menu", "status", "charts", "chart", "signals", "positions", "orders",
                "session", "balance", "history", "stats", "tests", "order", "review",
            } else None
            return view(*args) if view else self.view_menu()
        except TypeError:
            return Reply("Проверь параметры команды. Открой меню для подсказок.", (BACK,))
        except ValueError as exc:
            return Reply(str(exc), (BACK,))

    def _action(self, action, *args, label=None):
        self.pending = {key: value for key, value in self.pending.items() if value[0] >= self.clock()}
        key = token_urlsafe(12)
        self.pending[key] = (self.clock() + 90, action, args)
        return (label or "Подтвердить", f"c:{key}")

    def confirm(self, key):
        prepared = self.pending.pop(key, None)
        if prepared is None or prepared[0] < self.clock():
            return Reply("Подтверждение истекло. Открой действие снова.", (BACK,))
        _, action, args = prepared
        try:
            if action == "enter":
                trade = self.engine.confirm_entry(*args)
                if "entry_price" not in trade:
                    return Reply(trade.get("cancellation_reason") or trade["reason"], (BACK,))
                return Reply(f"Виртуальный вход · {trade['symbol']} {trade['action']}\n"
                             f"Цена {shown(trade['entry_price'], 5)} · объём {shown(trade['notional'])} USDT",
                             ((("Позиции", "v:positions"),), BACK))
            if action == "close":
                trade = self.engine.close_trade(*args)
                return Reply(f"{trade['symbol']} · закрыта\nИтог {shown(trade.get('pnl_net'), signed=True)} USDT",
                             ((("Журнал", "v:history"),), BACK))
            if action == "balance":
                self.engine.update_capital(*args)
                return self.view_balance()
            if action == "order":
                symbol, side, kind, amount, limit, stop, target = args
                order = self.engine.paper.place(symbol, side, kind, amount, self.engine.leverage,
                                                limit_price=limit, stop_loss=stop, take_profit=target)
                return Reply(f"{symbol} {side} · {order['status']}\n"
                             f"Количество {shown(order.get('quantity'), 6)}"
                             + (f"\n{order['reason']}" if order.get("reason") else ""), (BACK,))
            if action == "cancel":
                self.engine.paper.cancel(*args)
                return Reply("Виртуальная заявка отменена.", (BACK,))
            operations = {
                "start": self.engine.start_session, "pause": self.engine.pause_session,
                "resume": self.engine.resume_session, "stop": self.engine.stop_session,
            }
            operations[action](*args)
            return self.view_session()
        except ValueError as exc:
            return Reply(str(exc), (BACK,))

    def view_menu(self):
        return Reply("Торговый ассистент · виртуальные сделки\nВыбери раздел.", MENU)

    def view_status(self):
        health, status = self.market.health(), self.engine.status()
        mode = "публичные котировки Bybit" if health["source"] == "bybit" else "синтетические котировки"
        lines = [f"Источник · {mode}",
                 f"Поток · {'котировки свежие' if health.get('fresh') else 'ожидание свежих котировок'}",
                 f"Сессия · {TITLES.get(status['status'], 'ожидает')}", ""]
        for symbol in SYMBOLS:
            quote = self.market.snapshot(symbol)
            lines.append(f"{symbol} · {shown(quote.get('price'), 4)}"
                         + ("" if quote.get("fresh") else " · котировка устарела"))
        return Reply("\n".join(lines), (BACK,))

    def view_charts(self):
        return Reply("Выбери контракт и интервал свечей.",
                     tuple(tuple((f"{symbol.removesuffix('USDT')} {interval}м",
                                  f"v:chart:{symbol}:{interval}") for interval in MINUTES)
                           for symbol in market_symbols(self.market.health()["source"])) + (BACK,))

    def view_chart(self, symbol="BTCUSDT", interval="5"):
        symbol = self._symbol(symbol)
        if interval not in MINUTES:
            raise ValueError("Интервалы графика · 1, 5, 15 или 60 минут.")
        rows = self.market.candles(symbol, interval, limit=62)
        if not rows:
            return Reply("Свечи ещё загружаются.", ((("Графики", "v:charts"),), BACK))
        freshness = "свежие котировки" if self.market.snapshot(symbol).get("fresh") else "последние доступные свечи"
        return Reply(f"{symbol} · {interval} мин · {freshness}",
                     ((("Графики", "v:charts"),), BACK), chart_image(symbol, interval, rows))

    def view_session(self):
        status = self.engine.status()
        current = status["session"]
        buttons = []
        if current and current["status"] in ("RUNNING", "PAUSED"):
            options = (("pause", "Пауза"), ("stop", "Завершить")) if current["status"] == "RUNNING" else (
                ("resume", "Продолжить"), ("stop", "Завершить"),
            )
            buttons = [(self._action(action, current["id"], label=label),) for action, label in options]
        else:
            buttons = [(self._action("start", label="Запустить поиск сигналов"),)]
        text = f"Сессия · {TITLES.get(status['status'], status['status'])}"
        if current and current["status"] in ("RUNNING", "PAUSED"):
            text += f"\nПо расписанию до {stamp(current.get('ends_at'))}"
        return Reply(text, tuple(buttons) + (BACK,))

    def view_signals(self):
        current = self.engine.status()["session"]
        if not current or current["status"] != "RUNNING":
            return Reply("Запусти сессию для поиска сигналов.", ((("Сессия", "v:session"),), BACK))
        items = self.engine.list_signals(current["id"], limit=30)
        active = [row for row in items if row["status"] == "ACTIVE"]
        lines, buttons = [], []
        for row in active[:4]:
            lines.append(f"{row['symbol']} {row['action']}\n{row['reason']}\n"
                         f"Стоп {shown(row.get('stop_loss'), 5)} · цель {shown(row.get('take_profit'), 5)}")
            if not row.get("limit_state"):
                buttons.append((self._action("enter", row["id"], label=f"Подтвердить вход {row['symbol']}"),))
        if not lines:
            for symbol in SYMBOLS:
                latest = next((row for row in items if row["symbol"] == symbol), None)
                if latest:
                    lines.append(f"{symbol} · {latest['reason']}")
        text = ("\n\n".join(lines) if active else "Действующих сигналов пока нет.\n" + "\n".join(lines))
        return Reply(text, tuple(buttons) + ((("Обновить", "v:signals"),), BACK))

    def view_positions(self):
        positions = [trade for trade in self.engine.list_trades(limit=250) if trade["status"] == "OPEN"]
        lines, buttons = [], []
        for row in positions:
            quote = self.engine.execution_snapshot(row["symbol"], row.get("execution_profile"))
            mark = None
            if row.get("source") == quote.get("source") and quote.get("fresh"):
                try:
                    mark = self.engine._exit_amounts(row, quote)["pnl_net"]
                except (ValueError, KeyError):
                    pass
            lines.append(f"{row['symbol']} {row['action']} · {shown(row['notional'])} USDT\n"
                         f"Вход {shown(row['entry_price'], 5)} · стоп {shown(row.get('stop_loss'), 5)}\n"
                         f"Цель {shown(row.get('take_profit'), 5)} · если закрыть {shown(mark, signed=True)} USDT")
            if row.get("deadline_at") and (row.get("order_id") or row.get("execution_profile") in TIMED_PROFILES):
                start = row["opened_at"] + PROFIT_EXIT_DELAY_MS
                end = row["deadline_at"]
                timing = f"Выход в плюс с {stamp(start)} · " if start < end else ""
                lines[-1] += f"\n{timing}Лимит до {stamp(end)}"
            buttons.append((self._action("close", row["id"], label=f"Закрыть {row['symbol']} виртуально"),))
        return Reply("\n\n".join(lines) or "Открытых виртуальных позиций нет.", tuple(buttons) + (BACK,))

    def view_balance(self, amount=None, leverage=None):
        if amount is not None and leverage is not None:
            balance = price(amount.replace(",", "."))
            multiple = int(leverage)
            return Reply(f"Новый виртуальный баланс {shown(balance)} USDT · плечо ×{multiple}",
                         ((self._action("balance", balance, multiple, label="Сохранить баланс и плечо"),), BACK))
        if amount is not None:
            raise ValueError("Формат команды · /balance 50 10")
        data = self.engine.capital_view()
        return Reply(f"Виртуальный баланс · {shown(data['balance_usdt'])} USDT\n"
                     f"Доступно · {shown(data['available_usdt'])} USDT\n"
                     f"Плечо · ×{data['leverage']}\n"
                     f"Доступный объём · до {shown(data['max_notional_usdt'])} USDT\n\n"
                     "Изменить баланс и плечо · /balance 50 10", (BACK,))

    def view_history(self):
        closed = [row for row in self.engine.list_trades(limit=35) if row["status"] == "CLOSED"][:6]
        lines, buttons = [], []
        for row in closed:
            lines.append(f"{stamp(row.get('closed_at'))} · {row['symbol']} {row['action']} · "
                         f"{shown(row.get('pnl_net'), signed=True)} USDT · {EXITS.get(row.get('close_reason'), 'закрыта')}")
            if row.get("post_trade_review"):
                buttons.append(((f"Разбор {row['symbol']} · {stamp(row.get('closed_at'))}", f"v:review:{row['id']}"),))
        return Reply("\n".join(lines) or "Закрытых виртуальных сделок пока нет.", tuple(buttons) + (BACK,))

    def view_review(self, trade_id):
        row = next((item for item in self.engine.list_trades(limit=250) if item["id"] == trade_id), None)
        review = row.get("post_trade_review") if row else None
        if not review:
            return Reply("В журнале пока нет разбора этой сделки.", (BACK,))
        lines = [f"{row['symbol']} {row['action']}", review["explanation"]]
        for title, key in (("Что сработало", "worked"), ("Что проверить", "review")):
            if review[key]:
                lines += [title, *(f"• {item['text']}" for item in review[key])]
        return Reply("\n".join(lines), (BACK,))

    def view_stats(self):
        stats = self.engine.stats()
        rate = stats["win_rate"]
        return Reply(f"Закрыто · {stats['closed_trades']}\nВ плюс · {stats['wins']}\n"
                     f"Доля плюсовых · {shown(None if rate is None else rate * 100, 1)}%\n"
                     f"Чистый итог · {shown(stats['net_pnl'], signed=True)} USDT\n"
                     f"Комиссии · {shown(stats['fees'])} USDT\n"
                     f"Просадка · {shown(stats['max_drawdown'])} USDT", (BACK,))

    def view_orders(self):
        orders = self.engine.paper.open_orders()[:6]
        lines = [f"{row['symbol']} {row['action']} {row['kind']} · "
                 f"количество {shown(row.get('quantity'), 6)}" for row in orders]
        buttons = tuple((self._action("cancel", row["id"], label=f"Отменить {row['symbol']}"),)
                        for row in orders)
        lines += ["", "Рыночная заявка на 100 USDT · /order BTC LONG MARKET 100",
                  "Лимитная заявка · /order ETH SHORT LIMIT 100 1600"]
        return Reply("\n".join(lines).strip(), buttons + (BACK,))

    def view_order(self, symbol, direction, kind, amount, *levels):
        symbol, side, kind = self._symbol(symbol), direction.upper(), kind.upper()
        if side not in ("LONG", "SHORT") or kind not in ("MARKET", "LIMIT"):
            raise ValueError("Укажи LONG или SHORT и тип MARKET или LIMIT.")
        if (kind == "LIMIT" and len(levels) not in (1, 3)) or (kind == "MARKET" and len(levels) not in (0, 2)):
            raise ValueError("Рыночная · /order BTC LONG MARKET 100 [стоп цель]\n"
                             "Лимитная · /order ETH SHORT LIMIT 100 цена [стоп цель]")
        values = [price(value.replace(",", ".")) for value in levels]
        amount = price(amount.replace(",", "."))
        limit = values.pop(0) if kind == "LIMIT" else None
        stop, target = values if values else (None, None)
        return Reply(f"Виртуальная заявка · {symbol} {side} {kind}\n"
                     f"Объём {shown(amount)} USDT · плечо ×{self.engine.leverage}\n"
                     f"Лимит {shown(limit, 5)} · стоп {shown(stop, 5)} · цель {shown(target, 5)}",
                     ((self._action("order", symbol, side, kind, amount, limit, stop, target,
                                    label="Подтвердить заявку"),), BACK))

    def view_tests(self):
        catalog = self.report_root / "strategy-catalog"
        patterns = {"BTC/ETH +3 · строгий": "knowledge-3usdt-online-*/mean/report.json",
                    "BTC/ETH +3 · достижимость": "knowledge-3usdt-online-*/reach/report.json",
                    "BTC/ETH · ночной 3 к 1": "knowledge-overnight-*/report.json"}
        paths = {title: next(iter(sorted(catalog.glob(pattern), reverse=True)), None)
                 for title, pattern in patterns.items()}
        paths["SerCrypto"] = self.report_root.parent.parent / "bybit-sercrypto-lab/data/online/report.json"
        lines = []
        for title, file in paths.items():
            if file is None:
                continue
            try:
                row = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            code = row.get("state")
            state = ("завершён" if code == "COMPLETE" else "закрыт для входов" if code == "WAITING_FOR_END" else
                     "позиция открыта" if code == "TRACKING" else "ищет входы" if code == "SCANNING" else "ожидает")
            lines.append(f"{title}\n{state} · входов {row.get('opened', 0)} · закрыто {row.get('closed', 0)}\n"
                         f"Чистый итог {shown(row.get('net_usdt'), signed=True)} USDT "
                         f"· отчёт {(row.get('updated_at') or '')[11:16]}")
        return Reply("\n\n".join(lines) or "Отчётов онлайн-тестов пока нет.", (BACK,))

    def _symbol(self, value):
        symbol = value.upper().removesuffix("USDT") + "USDT"
        if symbol not in market_symbols(self.market.health()["source"]):
            raise ValueError("Выбери доступный контракт для текущего источника.")
        return symbol
