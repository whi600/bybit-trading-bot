"""Run SerCrypto with either candidate ranking against the public Bybit feed."""

from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from decimal import Decimal, ROUND_HALF_UP
from threading import Lock
from time import monotonic, time_ns

from .bybit_public import public
from .engine import Decision, MAX_HOLD_SECONDS
from .sercrypto_core import (ENTRY_WINDOW_MS, M5, M15, Bar, Context, Instrument, Quote, Rules, Setup,
                             crypto_perpetual, detect, eligible_contracts, make_plan, rank_relative, roll15, screen)

PROFILE = "sercrypto"
RELATIVE_PROFILE = "sercrypto-relative"
STRATEGY_IDS = (PROFILE, RELATIVE_PROFILE)
MIN_DAILY_CHANGE = .015
PLAN_FAILURES = {"funding_window": "фандинг до конца сделки", "entry_drift": "цена ушла из зоны входа",
                 "rr_after_cost": "цель к риску ниже 4:1", "spread_too_wide": "широкий спред",
                 "too_small_for_exchange": "размер ниже минимума Bybit", "invalid_levels": "цена за стопом или целью",
                 "leverage_or_liquidation_buffer": "недоступное плечо или близкая ликвидация"}


def now_ms():
    return time_ns() // 1_000_000


def bybit_decimal(value, increment):
    return format(Decimal(str(value)).quantize(Decimal(str(increment)).normalize(), rounding=ROUND_HALF_UP), "f")


class PlanRejected(ValueError):
    def __init__(self, reason):
        self.label = PLAN_FAILURES.get(reason, reason)
        super().__init__(f"План SerCrypto отклонён — {self.label}.")


class SerCryptoStrategy:
    name = "Python · SerCrypto (исходная версия)"
    execution_profile = PROFILE
    session_seconds = 4*60*60
    external_scan = True

    def __init__(self, *, source="bybit", request=public, rules=None, ranking="gain"):
        if ranking not in ("gain", "relative"):
            raise ValueError("Неизвестный отбор SerCrypto")
        self.source, self.request = source, request
        self.ranking = ranking
        self.strategy_id = PROFILE if ranking == "gain" else RELATIVE_PROFILE
        original_rules = rules or Rules.load()
        self.rules = rules or replace(original_rules, version="sercrypto-pullback-v2", min_daily_change=MIN_DAILY_CHANGE)
        self.rules = replace(self.rules, max_minutes=min(self.rules.max_minutes, MAX_HOLD_SECONDS//60))
        self.holding_seconds = self.rules.max_minutes*60
        self.knowledge_version = self.rules.version
        # A wider watchlist does not make an already traded breakout a new setup.
        self.setup_namespace = original_rules.version
        if ranking == "relative":
            self.name = "Python · SerCrypto (сила относительно BTC)"
            self.knowledge_version += "-btc-relative"
            self.setup_namespace += "-btc-relative"
        self._instruments = {}
        self._registry_loaded = None
        self._quotes = defaultdict(lambda: deque(maxlen=300))
        self._lock = Lock()
        self._quote_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sercrypto-quotes")
        self._watch_job = None
        self._watch_at = 0

    def close(self):
        self._quote_worker.shutdown(wait=False, cancel_futures=True)

    def _public(self, endpoint, **params):
        return self.request(endpoint, category="linear", **params)

    def instruments(self):
        if self._registry_loaded is not None and monotonic()-self._registry_loaded < 3600:
            return self._instruments
        registry = {}
        visited = set()
        cursor = ""
        while cursor not in visited:
            visited.add(cursor)
            response = self._public("instruments-info", status="Trading", limit=1000, cursor=cursor)["result"]
            for row in response["list"]:
                if crypto_perpetual(row):
                    qty = row["lotSizeFilter"]
                    name = row["symbol"]
                    registry[name] = Instrument(name, int(row["launchTime"]), float(row["priceFilter"]["tickSize"]),
                                                float(qty["qtyStep"]), float(qty["minOrderQty"]),
                                                float(qty["minNotionalValue"]), float(qty["maxMktOrderQty"]),
                                                float(row["leverageFilter"]["maxLeverage"]),
                                                int(row["fundingInterval"])*60_000)
            cursor = response.get("nextPageCursor")
            if not cursor:
                if "BTCUSDT" not in registry:
                    raise ValueError("Нет данных BTCUSDT в скринере SerCrypto.")
                self._instruments, self._registry_loaded = registry, monotonic()
                return registry
        raise ValueError("Bybit повторил страницу скринера SerCrypto.")

    def _store_quote(self, symbol, at, row):
        received = now_ms()
        quote = Quote.from_row(at, row)
        if not -2_000 <= received-at <= 5_000 or not 0 < quote.bid <= quote.ask:
            return None
        snapshot = {"symbol": symbol, "source": self.source, "bid": quote.bid, "ask": quote.ask,
                    "price": quote.mid, "ts": at, "exchange_ts": at, "received_at": received,
                    "snapshot_at_ms": received, "next_funding_at_ms": quote.next_funding, "ask_size": quote.ask_size,
                    "mark_price": float(row.get("markPrice") or quote.mid), "fresh": True}
        with self._lock:
            buffer = self._quotes[symbol]
            if not buffer or at > buffer[-1]["ts"]:
                buffer.append(snapshot)
            return dict(buffer[-1])

    def snapshot(self, symbol):
        with self._lock:
            buffer = self._quotes.get(symbol)
            result = dict(buffer[-1]) if buffer else {"symbol": symbol, "source": self.source, "fresh": False}
        current = now_ms()
        if "ts" in result:
            result["fresh"] = -2_000 <= current-result["ts"] <= 5_000
            result["snapshot_at_ms"] = current
        return result

    def quotes(self, symbol, first, until):
        with self._lock:
            return [dict(row) for row in self._quotes.get(symbol, ()) if first <= row["ts"] <= until]

    def _fetch_quote(self, symbol):
        response = self._public("tickers", symbol=symbol)
        return next((self._store_quote(symbol, int(response["time"]), row)
                     for row in response["result"]["list"] if row["symbol"] == symbol), None)

    def track(self, symbols, at):
        if (self.source == "bybit" and symbols and at-self._watch_at >= 1_000
                and (self._watch_job is None or self._watch_job.done())):
            self._watch_at = at
            self._watch_job = self._quote_worker.submit(self._watch, tuple(symbols))

    def _watch(self, symbols):
        for symbol in symbols:
            try:
                self._fetch_quote(symbol)
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _history(self, symbol, at):
        start = at-68*M15
        response = self._public("kline", symbol=symbol, interval=5, start=start, end=at-1, limit=204)
        rows = response["result"]["list"]
        bars = sorted((Bar(int(row[0]), *map(float, row[1:7])) for row in rows
                       if start <= int(row[0]) < at), key=lambda bar: bar.at)
        if len(bars) < 52*3 or bars[-1].at+M5 != at:
            return None
        return roll15(bars), bars

    def scan_market(self, at, equity, leverage):
        if self.source != "bybit":
            return {}, "Для скринера SerCrypto выбери режим Bybit.", False
        specs = self.instruments()
        response = self._public("tickers")
        observed = int(response["time"])
        if not -2_000 <= now_ms()-observed <= 5_000:
            return {}, "Скринер ждёт свежие данные Bybit.", True
        at = observed//M5*M5
        contexts = {}
        for row in response["result"]["list"]:
            if row["symbol"] in specs:
                try:
                    contexts[row["symbol"]] = Context(float(row["price24hPcnt"]), float(row["turnover24h"]))
                except (TypeError, ValueError, KeyError):
                    continue
        pool_names = eligible_contracts(contexts, specs, self.rules, at) if self.ranking == "relative" else (
            screen(contexts, specs, self.rules, at))
        if not pool_names:
            return {}, "По обороту и росту за сутки контракты не прошли фильтр SerCrypto.", False
        histories = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {symbol: pool.submit(self._history, symbol, at) for symbol in ("BTCUSDT", *pool_names)}
            for symbol, future in futures.items():
                try:
                    history = future.result()
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if history is not None:
                    histories[symbol] = history
        if "BTCUSDT" not in histories:
            return {}, "Скринер ждёт закрытые свечи BTC для сравнения.", True
        checked = len(histories)-1
        chosen, scores = (rank_relative(pool_names, contexts, histories, at, self.rules.limit_candidates)
                          if self.ranking == "relative" else (pool_names, {}))
        if not chosen:
            return {}, "Нет непрерывной истории M15 для расчёта силы к BTC.", True
        candidates = {}
        rejections = Counter()
        for symbol in chosen:
            if symbol not in histories:
                continue
            longer, shorter = histories[symbol]
            setup, _ = detect(symbol, longer, shorter, histories["BTCUSDT"][0], contexts[symbol], self.rules, at)
            if setup is None:
                continue
            try:
                quote = self._fetch_quote(symbol)
            except (OSError, ValueError, KeyError, TypeError):
                rejections["нет котировки"] += 1
                continue
            if not quote:
                rejections["нет котировки"] += 1
                continue
            if not 0 <= quote["ts"]-setup.at < ENTRY_WINDOW_MS:
                rejections["истекло окно входа"] += 1
                continue
            try:
                self.plan(asdict(setup), quote, equity, leverage)
            except PlanRejected as exc:
                rejections[exc.label] += 1
                continue
            except ValueError:
                rejections["план устарел"] += 1
                continue
            evidence = [f"Оборот за сутки {setup.daily_turnover:,.0f} USDT", f"Объём импульса {setup.volume_spike:.1f}×",
                        f"Корреляция с BTC {setup.btc_correlation:.2f}"]
            context = {"scenario": PROFILE, "scenario_title": "Пробой наклонной после импульса",
                       "signal_at_ms": setup.at, "boundary": setup.line, "setup": asdict(setup),
                       "ranking": self.ranking}
            if symbol in scores:
                context["relative_strength"] = scores[symbol]
                evidence.append(f"Движение за вычетом BTC за закрытый час {scores[symbol]:+.2%}")
            candidates[symbol] = (quote, Decision(
                "LONG", "SerCrypto: подтверждён пробой наклонной на закрытой пятиминутной свече",
                setup_key=f"{self.setup_namespace}:{setup.key}", invalidation_price=setup.line,
                stop_loss=setup.stop, take_profit=setup.target, knowledge_version=self.knowledge_version,
                invalidation="Цена вернулась под наклонную или закрылось окно входа",
                evidence=tuple(evidence), knowledge_context=context,
            ))
        detail = f"Данные по {checked} из {len(pool_names)} контрактов. В списке {len(chosen)}, планов {len(candidates)}."
        if rejections:
            detail += " Причины отказа — " + ", ".join(f"{reason} × {count}" for reason, count in rejections.most_common(2)) + "."
        return candidates, detail, not candidates and checked < len(pool_names)

    def plan(self, setup_data, snapshot, equity, leverage):
        setup = Setup(**setup_data)
        quote = Quote(snapshot["ts"], float(snapshot["bid"]), float(snapshot["ask"]),
                      int(snapshot.get("next_funding_at_ms") or 0), snapshot.get("ask_size"))
        if not 0 <= quote.at-setup.at < ENTRY_WINDOW_MS:
            raise ValueError("Окно входа SerCrypto истекло")
        instrument = self._instruments.get(setup.symbol)
        if instrument is None:
            raise ValueError("Скринер ждёт биржевые параметры контракта")
        rules = self.rules if leverage == self.rules.leverage else replace(self.rules, leverage=leverage)
        plan, reason = make_plan(setup, quote, instrument, rules, float(equity))
        if plan is None:
            raise PlanRejected(reason)
        return plan

    def order_values(self, symbol, fields):
        instrument = self._instruments[symbol]
        return {"quantity": bybit_decimal(fields["quantity"], instrument.step),
                "take_profit": bybit_decimal(fields["take_profit"], instrument.tick),
                "stop_loss": bybit_decimal(fields["stop_loss"], instrument.tick)}
