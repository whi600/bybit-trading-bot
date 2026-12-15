"""Bybit tape and the tested level-hold paper entry and exit rules."""

from collections import OrderedDict, deque
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite, log1p
from statistics import median
from threading import RLock

from .capital import liquidation_level


PROFILE = "level-hold"
SYMBOLS = ("SOLUSDT", "XRPUSDT", "HYPEUSDT", "LINKUSDT", "DOGEUSDT")
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
DELAY_MS = 30_000
SIGNAL_MS = 55_000
LIMIT_MS = 60_000
PROFIT_EXIT_DELAY_MS = 30*60_000
DAILY_TRADES = 10
EXTENDED_DAILY_TRADES = 12
EXTENSION_PROFIT = Decimal("0.50")
MAKER = Decimal("0.0002")
TAKER = Decimal("0.00055")
SLIPPAGE = Decimal("0.0001")
STOP = Decimal("0.0065")
MAX_SPREAD = Decimal("0.0005")
MAX_CHASE = STOP/2
MAX_TAPE_TRADE_IDS = 5_000


@dataclass
class TapeState:
    history: deque
    trade_ids: OrderedDict
    book: dict | None = None
    ticker: dict | None = None
    ticker_at: int = 0
    low_bid: float | None = None
    high_ask: float | None = None
    buy: float = 0.
    sell: float = 0.
    highest_buy: float = 0.
    lowest_sell: float | None = None
    after_entry: dict | None = None


class LevelTape:
    def __init__(self):
        self.lock = RLock()
        self.enabled = False
        self.reset()

    def reset(self):
        with self.lock:
            self.states = {symbol: TapeState(deque(maxlen=420), OrderedDict()) for symbol in SYMBOLS}
            self.second = None

    def reset_streams(self):
        with self.lock:
            self.states = {symbol: TapeState(state.history, state.trade_ids) for symbol, state in self.states.items()}
            self.second = None

    def enable(self, enabled):
        with self.lock:
            if self.enabled == enabled:
                return
            self.enabled = enabled
            self.reset()

    @staticmethod
    def fresh_book(book, now):
        return bool(book and 0 <= now-book["received_at"] <= 3_200
                    and -1_500 <= now-book["exchange_ts"] <= 3_500)

    def _quote(self, state, now):
        if not self.fresh_book(state.book, now):
            return None
        quote = state.book.copy()
        if state.ticker and 0 <= now-state.ticker_at <= 10_000:
            quote.update(state.ticker)
        quote["fresh"] = True
        return quote

    def advance(self, now):
        with self.lock:
            if not self.enabled:
                return
            second = now//1000
            if self.second is None:
                self.second = second
            if second <= self.second:
                return
            # A large outage creates a gap rather than repeating an old book.
            for slot in range(max(self.second, second-4), second):
                last = (slot+1)*1000-1
                for state in self.states.values():
                    if (quote := self._quote(state, last)) is not None:
                        quote.update(ts=last, received_at=last,
                                     bid_low=state.low_bid or quote["bid"], ask_high=state.high_ask or quote["ask"],
                                     buy=state.buy, sell=state.sell, highest_buy=state.highest_buy,
                                     lowest_sell=state.lowest_sell)
                        if state.after_entry and state.after_entry["opened_at"]//1000 == slot:
                            quote["after_entry"] = state.after_entry
                        state.history.append(quote)
                    state.after_entry = None
                    state.low_bid = state.high_ask = state.lowest_sell = None
                    state.buy = state.sell = state.highest_buy = 0.
            self.second = second

    def ingest(self, payload, now):
        parts = payload["topic"].split(".")
        kind, symbol = parts[0], parts[-1]
        with self.lock:
            if not self.enabled or symbol not in self.states:
                return
            second = now//1000
            if second != self.second:
                self.advance(now)
            if second != self.second:
                return
            state = self.states[symbol]
            data = payload["data"]
            if kind == "orderbook":
                if payload["type"] != "snapshot" or not data["b"] or not data["a"]:
                    return
                bid, bq = map(float, data["b"][0])
                ask, aq = map(float, data["a"][0])
                stamp = int(payload.get("cts") or payload["ts"])
                if not all(map(isfinite, (bid, ask, bq, aq))) or not (0 < bid < ask and bq > 0 and aq > 0):
                    return
                if not -1_500 <= now-stamp <= 3_500 or (state.book and stamp < state.book["exchange_ts"]):
                    return
                state.book = {"symbol": symbol, "source": "bybit", "ts": now, "received_at": now,
                              "exchange_ts": stamp, "bid": bid, "ask": ask, "price": (bid+ask)/2,
                              "bid_size": bq, "ask_size": aq}
                state.low_bid = min(bid, state.low_bid or bid)
                state.high_ask = max(ask, state.high_ask or ask)
                if part := state.after_entry:
                    part["bid_low"] = min(bid, part["bid_low"])
                    part["ask_high"] = max(ask, part["ask_high"])
            elif kind == "publicTrade":
                for item in data:
                    deal_id = item.get("i")
                    if (item.get("RPI") or item["s"] != symbol or not isinstance(deal_id, str) or not deal_id
                            or deal_id in state.trade_ids or item["S"] not in ("Buy", "Sell")):
                        continue
                    # Completed seconds are immutable and can drive already-posted orders.
                    if int(item["T"]) // 1000 != second:
                        continue
                    price, size = float(item["p"]), float(item["v"])
                    value = price * size
                    if not (isfinite(value) and price > 0 and size > 0 and value > 0):
                        continue
                    state.trade_ids[deal_id] = None
                    if len(state.trade_ids) > MAX_TAPE_TRADE_IDS:
                        state.trade_ids.popitem(last=False)
                    if item["S"] == "Buy":
                        state.buy += value
                        state.highest_buy = max(state.highest_buy, price)
                    else:
                        state.sell += value
                        state.lowest_sell = min(price, state.lowest_sell or price)
                    if (part := state.after_entry) and int(item["T"]) >= part["opened_at"]:
                        if item["S"] == "Buy":
                            part["highest_buy"] = max(part["highest_buy"], price)
                        else:
                            part["lowest_sell"] = min(part["lowest_sell"] or price, price)
            elif kind == "tickers":
                if payload["type"] == "snapshot":
                    state.ticker = {}
                if state.ticker is None or int(payload["ts"]) < state.ticker_at:
                    return
                state.ticker_at = int(payload["ts"])
                for key, name, parse in (("nextFundingTime", "next_funding_at_ms", int),
                                         ("markPrice", "mark_price", float)):
                    if value := data.get(key):
                        state.ticker[name] = parse(value)

    def snapshot(self, symbol, now):
        with self.lock:
            state = self.states[symbol]
            quote = self._quote(state, now)
            if quote and self.second == now//1000:
                # The last incomplete second isn't in quotes() yet.
                quote.update(bid_low=state.low_bid or quote["bid"], ask_high=state.high_ask or quote["ask"])
            return quote or {"symbol": symbol, "source": "bybit", "fresh": False}

    def snapshot_for_entry(self, symbol, now):
        # Split only the fill second for exits. Keep the complete bucket for detection.
        with self.lock:
            self.advance(now)
            quote = self.snapshot(symbol, now)
            if quote["fresh"]:
                self.states[symbol].after_entry = {
                    "opened_at": now, "bid_low": quote["bid"], "ask_high": quote["ask"],
                    "highest_buy": 0., "lowest_sell": None,
                }
            return quote

    def quotes(self, symbol, first, until):
        with self.lock:
            return [q.copy() for q in self.states[symbol].history if first <= q["ts"] <= until]


def detect(history, at):
    """Evaluate the frozen level-hold rule using only complete past seconds."""
    return _detect(history, at, shadow=False)


def detect_shadow(history, at):
    """Label adjacent scenarios while keeping all other entry filters in place."""
    return _detect(history, at, shadow=True)


def _detect(history, at, *, shadow):
    at = at//1000
    samples = {row["ts"]//1000: row for row in history}
    old, recent = at-40, at-10
    if not all(t in samples for t in (old+1, recent, at)):
        return None
    window = lambda first, last: [samples[t] for t in range(first, last+1) if t in samples]
    if len(window(at-119, at)) < 110:
        return None
    pressure, bounce = window(old+1, recent), window(recent+1, at)
    if len(pressure)+len(bounce) < 37:
        return None
    baseline = max(1., 3*median(sum(q["buy"]+q["sell"] for q in window(start, start+9))
                                for start in range(old-229, old, 10)))
    buy, sell = (sum(q[side] for q in pressure) for side in ("buy", "sell"))
    total = buy+sell
    last = samples[at]
    spread = (last["ask"]-last["bid"])/last["price"]*10_000
    if total < max(10_000, 1.7*baseline) or spread > 5.:
        return None
    share = max(buy, sell)
    if share < (.64 if shadow else .67)*total:
        return None
    before = window(old-179, old)
    if not before:
        return None
    direction = 1 if sell > buy else -1
    relief = direction*(last["price"]/samples[recent]["price"]-1)*10_000
    impact = direction*(samples[recent]["price"]/samples[old+1]["price"]-1)*10_000
    weak_pressure, weak_rebound = share < .67*total, relief < 1.5
    if impact < -14. or relief < (1.15 if shadow else 1.5) or (weak_pressure and weak_rebound):
        return None
    if direction > 0:
        level = min(q["bid_low"] for q in before)
        extreme = min(q["bid_low"] for q in pressure)
        distance = (extreme/level-1)*10_000
        holds = min(q["bid_low"] for q in bounce) >= extreme
    else:
        level = max(q["ask_high"] for q in before)
        extreme = max(q["ask_high"] for q in pressure)
        distance = (level/extreme-1)*10_000
        holds = max(q["ask_high"] for q in bounce) <= extreme
    if not holds or not -2. <= distance <= 2.5:
        return None
    volume = log1p(total/baseline)
    idea = {"direction": direction, "reference_mid": last["price"], "level": level, "pressure_usdt": total,
            "pressure_share": share/total, "relief_bps": relief, "score": volume+relief/12-spread/2.5}
    if shadow:
        bid_size, ask_size = last["bid_size"], last["ask_size"]
        imbalance = (bid_size-ask_size)/(bid_size+ask_size)
        family = "pressure" if weak_pressure else "rebound" if weak_rebound else "base"
        idea.update(family=family, features=((2*share/total-1)/.35, relief/2.5, impact/12,
                                            distance/2.5, volume, spread/2.5, direction*imbalance/2))
    return idea


def round_tick(value, tick, *, up):
    return (value/tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*tick


def levels(idea, quote, lot, equity, leverage, *, market_entry=False):
    side = idea["direction"]
    bid, ask = (Decimal(str(quote[k])) for k in ("bid", "ask"))
    mid = (bid+ask)/2
    if (ask-bid)/mid > MAX_SPREAD:
        raise ValueError("Спред выше 0,05%")
    if side*(mid/Decimal(str(idea["reference_mid"]))-1) > MAX_CHASE:
        raise ValueError("Цена ушла более чем на 0,325% в направлении сигнала")
    tick = lot.price_step
    if not tick:
        raise ValueError("Ожидаем шаг цены Bybit")
    # The independent shadow study still models the original post-only order.
    if market_entry:
        entry = (ask if side == 1 else bid)*(1+side*SLIPPAGE)
        entry_fee = TAKER
    else:
        entry = bid if side == 1 else ask
        entry_fee = MAKER
    stop = round_tick(entry*(1-side*STOP), tick, up=side < 0)
    stop_fill = stop*(1-side*SLIPPAGE)
    loss_per_coin = side*(entry-stop_fill) + entry_fee*entry + TAKER*stop_fill
    target = round_tick((side*entry+entry_fee*entry+3*loss_per_coin)/(side-MAKER), tick, up=side > 0)
    per_coin = entry*(1/Decimal(leverage)+entry_fee+TAKER)
    cap = min(Decimal("0.50"), equity/100)
    depth = Decimal(str(quote["ask_size" if side == 1 else "bid_size"]))
    size = lot.bound(min(equity*Decimal("0.98")/per_coin, cap/loss_per_coin, depth), entry, leverage)
    lot.validate(size, entry, leverage)
    liq = liquidation_level(entry, size, leverage, side, lot)
    if not 0 < size or stop <= 0 or target <= 0 or (liq is not None and side*(stop-liq) <= 0):
        raise ValueError("Размер, стоп или запас до ликвидации вне допустимого диапазона")
    return entry, stop, target, tick, size, size*per_coin, size*loss_per_coin


def traded_through(quote, limit, tick, side):
    key, bbo = ("lowest_sell", "bid") if side > 0 else ("highest_buy", "ask")
    matched = quote.get(key)
    return matched is not None and all(side*(Decimal(str(value))-limit) < -tick/2
                                       for value in (matched, quote[bbo]))


def stop_touched(quote, stop, side):
    extreme, top = ("bid_low", "bid") if side > 0 else ("ask_high", "ask")
    return side*(Decimal(str(quote.get(extreme, quote[top])))-stop) <= 0


class LevelHoldStrategy:
    strategy_id = execution_profile = PROFILE
    name = "Python · удержание уровня"
    knowledge_version = "level-hold-market-v3"
    holding_seconds = 90*60
    session_seconds = 3*60*60
