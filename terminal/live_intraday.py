"""Run #41, #44 and #9 on public Bybit data with isolated paper portfolios."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
import gzip
import json
from math import isfinite
from pathlib import Path
from shutil import which
from subprocess import run
from threading import Event, Lock, Thread
from time import monotonic, sleep

from .bybit_public import instrument_lot, public
from .capital import CapitalSettings
from .ema_chart import apply_chart, bracket_check, chart_context, forecast_pullback, pullback_paths, visual_pullback
from .intraday import (BTC, ETH, SPOT_BTC, BOOK_AGE, COST_POLICY, FIRST_NET_POLICY, GROSS_COST_MULTIPLE, HORIZON,
                       LOSS_COST_MULTIPLE, MINUTE_MS, PAIR_LOOKBACK, PULLBACK_BRACKET_POLICY, RECOVERY_LIMIT, STEP,
                       TRAILING_COST_MULTIPLE, TRAILING_PEAK_FRACTION, TRAILING_POLICY, Book, Check, Expiry, PaperLane, Sizing,
                       carry_check, fit_pair, pair_check, pullback_check, pullback_samples, pullbacks)
from .market import BYBIT_WS, DAY_MS, Candle, OrderBook, _now_ms

PROJECT = Path(__file__).resolve().parents[1]
OUTPUT = PROJECT / "data/strategy-catalog"


def nearest_expiry(now):
    response = public("instruments-info", category="linear", baseCoin="BTC", status="Trading", limit=1000)
    contracts = [Expiry(row["symbol"], int(row["deliveryTime"])) for row in response["result"]["list"]
                 if row["settleCoin"] == "USDT" and row["contractType"] == "LinearFutures"
                 and int(row["deliveryTime"]) > now]
    return min(contracts, key=lambda row: row.at, default=None)


def delivery(expiry):
    response = public("delivery-price", category="linear", symbol=expiry.symbol)
    for row in response["result"]["list"]:
        if row["symbol"] == expiry.symbol and int(row["deliveryTime"]) == expiry.at:
            price = float(row["deliveryPrice"])
            if isfinite(price) and price > 0:
                return price
    return None


def history(key, interval):
    category, symbol = key
    response = public("kline", category=category, symbol=symbol, interval=interval, limit=240)
    period = interval * MINUTE_MS
    return {int(row[0]): (int(row[0]), *map(float, row[1:6])) for row in response["result"]["list"]
            if int(row[0]) + period <= int(response["time"])}


def calibration_history(pool, directory, symbols, now):
    until = now // STEP * STEP
    since = until - 30 * DAY_MS
    step = 1000 * STEP
    output = {}
    pending = {}
    for key in symbols:
        category, symbol = key
        file = directory / f"live15-{symbol}-linear-5.json.gz"
        if file.is_file():
            with gzip.open(file, "rt", encoding="utf-8") as source:
                rows = json.load(source)
            if rows and 0 <= until - rows[-1][0] - STEP <= DAY_MS and rows[0][0] <= since + DAY_MS:
                output[key] = rows
                continue
        requests = [pool.submit(public, "kline", category=category, symbol=symbol, interval=5, limit=1000,
                                start=start, end=min(start + step, until) - 1) for start in range(since, until, step)]
        pending[key] = (file, requests)
    for key, (file, requests) in pending.items():
        by_time = {int(row[0]): [int(row[0]), *map(float, row[1:])] for job in requests
                   for row in job.result()["result"]["list"] if since <= int(row[0]) < until}
        rows = [by_time[t] for t in range(since, until, STEP)]
        file.parent.mkdir(parents=True, exist_ok=True)
        temp = file.with_suffix(".tmp")
        with gzip.open(temp, "wt", encoding="utf-8") as stream:
            json.dump(rows, stream, separators=(",", ":"))
        temp.replace(file)
        output[key] = rows
    return output


class LiveState:
    def __init__(self):
        self.lock = Lock()
        self.books = {}
        self.funding = {}
        self.marks = {}
        self.bars = {}
        self.sockets = {}

    def bootstrap(self, key, interval, rows):
        with self.lock:
            self.bars.setdefault((key, interval), {}).update(rows)

    def frame(self, include_history=False):
        with self.lock:
            at = _now_ms()
            rates = {key: at_ms for key, (at_ms, updated) in self.funding.items() if 0 <= at - updated <= 15_000}
            bars = {key: series.copy() for key, series in self.bars.items()} if include_history else {}
            marks = {key: price for key, (price, time) in self.marks.items() if -1_000 <= at - time <= BOOK_AGE}
            return at, self.books.copy(), rates, self.sockets.copy(), bars, marks


class PublicStream:
    def __init__(self, state, category, symbols, *, perp_context=False):
        self.state = state
        self.category = category
        self.symbols = symbols
        self.context = perp_context
        self.stop = Event()
        self.worker = Thread(target=self.run, daemon=True, name=f"bybit-live15-{category}")

    def publish_status(self, status):
        with self.state.lock:
            self.state.sockets[self.category] = status

    def run(self):
        from .desktop_socket import DesktopSocket

        url = BYBIT_WS.rsplit("/", 1)[0] + "/" + self.category
        topics = [f"orderbook.50.{symbol}" for symbol in self.symbols]
        if self.category == "linear":
            topics.extend(f"tickers.{symbol}" for symbol in self.symbols)
        if self.context:
            topics.extend(f"{topic}.{symbol}" for topic in ("kline.1", "kline.5") for _, symbol in (BTC, ETH))
        delay = 1
        while not self.stop.is_set():
            connection = None
            books = {symbol: OrderBook() for symbol in self.symbols}
            try:
                connection = DesktopSocket(url, timeout=8)
                connection.settimeout(0.5)
                connection.send(json.dumps({"op": "subscribe", "args": topics}))
                self.publish_status("connected")
                last = monotonic()
                next_ping = last + 15
                while not self.stop.is_set():
                    now = monotonic()
                    if now - last > 25:
                        raise ConnectionError("no Bybit messages for 25s")
                    if now >= next_ping:
                        connection.send('{"op":"ping"}')
                        next_ping = now + 15
                    try:
                        frame = json.loads(connection.recv())
                    except TimeoutError:
                        continue
                    last = monotonic()
                    delay = 1
                    if frame.get("op") == "subscribe" and frame.get("success") is False:
                        raise ConnectionError(str(frame.get("ret_msg")))
                    if "topic" in frame:
                        self.apply(frame, books)
            except (OSError, TypeError, ValueError, KeyError) as exc:
                self.publish_status(f"reconnecting: {str(exc)[:160]}")
            finally:
                with self.state.lock:
                    for symbol in self.symbols:
                        key = self.category, symbol
                        self.state.books.pop(key, None)
                        self.state.funding.pop(key, None)
                        self.state.marks.pop(key, None)
                if connection:
                    connection.close()
            self.stop.wait(delay)
            delay = min(delay * 2, 10)

    def apply(self, frame, local_books):
        topic, *_, symbol = frame["topic"].split(".")
        key = self.category, symbol
        data = frame["data"]
        at = int(frame["ts"])
        if topic == "orderbook":
            book = local_books[symbol]
            if not book.apply(data, frame["type"], int(frame.get("cts", at)), _now_ms()):
                return
            bid, ask = book.top()
            if bid is not None and ask is not None and bid < ask:
                convert = lambda levels: tuple((float(px), float(qty)) for px, qty in levels.items())
                quote = Book(book.exchange_ts, convert(book.bids), convert(book.asks))
                with self.state.lock:
                    self.state.books[key] = quote
        elif topic == "tickers":
            with self.state.lock:
                current = self.state.funding.get(key)
                next_time = data.get("nextFundingTime")
                if next_time or current:
                    self.state.funding[key] = (int(next_time) if next_time else current[0], _now_ms())
                previous = self.state.marks.get(key)
                mark = data.get("markPrice")
                if mark or previous:
                    value = float(mark) if mark else previous[0]
                    if isfinite(value) and value > 0 and (previous is None or previous[1] <= at):
                        self.state.marks[key] = value, at
        elif topic == "kline":
            for item in data:
                if item["confirm"] is not True:
                    continue
                interval = int(item["interval"])
                candle = Candle.parse(item["start"], item["open"], item["high"], item["low"], item["close"],
                                      item["volume"], True, interval)
                if candle.time + interval * MINUTE_MS <= at:
                    row = (candle.time, *(float(getattr(candle, name)) for name in ("open", "high", "low", "close", "volume")))
                    with self.state.lock:
                        series = self.state.bars.setdefault((key, interval), {})
                        series[candle.time] = row
                        if len(series) > 300:
                            series.pop(min(series))


class Predictor:
    def __init__(self, calibration, ema_mode="legacy"):
        self.calibration = {}
        self.samples = {}
        self.paths = {}
        self.ema_mode = ema_mode
        self.charts = {}
        self.visual_setups = {}
        self.fit = None
        self.fit_at = None
        self.setups = {}
        self.setup_at = {}
        for key, rows in calibration.items():
            self.calibration[key] = {row[0]: row for row in rows[-750:]}
            setups = pullbacks(rows)
            self.samples[key] = pullback_samples(rows, setups)
            if ema_mode in ("calibrated", "chart"):
                self.paths[key] = pullback_paths(rows, setups)

    def refresh(self, now, bars, strategies):
        if "41" in strategies:
            last_minute = now // MINUTE_MS * MINUTE_MS
            if self.fit_at != last_minute or self.fit is None:
                inputs = {key: bars.get((key, 1), {}) for key in (BTC, ETH)}
                self.fit = fit_pair(inputs, last_minute)
                self.fit_at = last_minute
        if "9" in strategies:
            last_five = now // STEP * STEP
            for key in (BTC, ETH):
                if self.setup_at.get(key) == last_five:
                    continue
                latest = bars.get((key, 5), {})
                if last_five - STEP not in latest:
                    continue
                combined = self.calibration[key] | latest
                rows = [combined[t] for t in sorted(combined) if t + STEP <= last_five]
                setups = pullbacks(rows)
                setup = setups[-1] if setups and setups[-1].at == last_five else None
                self.setups[key] = setup
                if setup is not None and self.ema_mode == "chart":
                    self.charts[key] = chart_context(rows, setup)
                if self.ema_mode == "candles":
                    self.visual_setups[key], self.charts[key] = visual_pullback(rows, last_five)
                self.setup_at[key] = last_five


def choose_pullback(predictor, books, rates, now, sizing, *, policy, legacy_control=False):
    mode = "legacy" if legacy_control else predictor.ema_mode
    setups = predictor.visual_setups if mode == "candles" else predictor.setups
    checks = []
    for key, setup in setups.items():
        if setup is None:
            continue
        if mode == "legacy":
            check = pullback_check(key, setup, predictor.samples[key][setup.side], books, rates, now, sizing, policy=policy)
        else:
            candidate, bracket = bracket_check(key, setup, books, rates, now, sizing)
            if mode == "calibrated":
                check = forecast_pullback(candidate, bracket, setup, predictor.paths[key][setup.side])
            else:
                check = apply_chart(candidate, bracket, predictor.charts[key])
                if check.entry and mode == "chart":
                    forecast = forecast_pullback(candidate, bracket, setup, predictor.paths[key][setup.side])
                    details = forecast.entry.analysis if forecast.entry else {}
                    analysis = {**check.entry.analysis, **details,
                                "calibrated_ema_net_usdt": forecast.projected}
                    check = replace(check, entry=replace(check.entry, analysis=analysis))
        checks.append(check)
    return max(checks, key=lambda item: (item.entry is not None, item.signal,
                                        item.projected if item.projected is not None else -float("inf")),
               default=Check("no_setup"))


def utc(at):
    return datetime.fromtimestamp(at / 1000, UTC).isoformat(timespec="seconds")


def parse_end_time(value):
    try:
        end = datetime.fromisoformat(value)
        if end.tzinfo is None:
            raise ValueError("timezone required")
        return round(end.timestamp() * 1000)
    except (ValueError, OverflowError) as exc:
        raise ValueError("Specify an ISO time with a timezone, for example 2026-11-25T06:00:00+05:00.") from exc


def entry_deadline(args, now):
    end = args.until if args.until is not None else now + round(args.minutes * MINUTE_MS)
    if not 0 < end - now <= DAY_MS:
        raise ValueError("The entry window must be positive and at most 24 hours.")
    return end


def format_status(lanes):
    return " ".join(f"#{rule}: {sum(x['event']=='entry' for x in lane.events)} in / "
                    f"{sum(x['event']=='close' for x in lane.events)} out" for rule, lane in lanes.items())


def save(path, started, scanning_until, sample_interval, expiry, lane_meta, lanes, coverage, calibration, status,
         *, policy, ema_mode, finished=None):
    trailing = policy == TRAILING_POLICY
    payload = {"source": "Bybit public market / paper", "started_at": started, "finished_at": finished,
               "scanning_until": scanning_until, "coverage_sample_interval_ms": sample_interval,
               "next_expiry": {"symbol": expiry.symbol, "at": expiry.at} if expiry else None,
               "exit_policy": policy, "ema_mode": ema_mode, "max_hold_ms": HORIZON,
               "gross_cost_multiple": TRAILING_COST_MULTIPLE if trailing else GROSS_COST_MULTIPLE,
               "planned_loss_cost_multiple": LOSS_COST_MULTIPLE,
               "max_nonpositive_ms": None if trailing else RECOVERY_LIMIT,
               "locked_peak_fraction": TRAILING_PEAK_FRACTION if trailing else None,
               "paper_capital": {"balance_usdt": float(next(iter(lanes.values())).capital.balance),
                                 "leverage": next(iter(lanes.values())).capital.leverage, "mode": "isolated"},
               "calibration_samples": calibration, "feed_status": status, "coverage": coverage,
               "strategies": {rule: {"policy": lane_meta[rule]["policy"],
                                     "checks": dict(lane.counts), "events": lane.events,
                                     "active_since": lane.active.at if lane.active else None,
                                     "blocked": lane.blocked, "gate_ranges": lane_meta[rule],
                                     "balance_usdt": float(lane.balance),
                                     "reserved_usdt": sum(leg.allocated for leg in lane.active.entry.legs) if lane.active else 0}
                              for rule, lane in lanes.items()}}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def track(meta, check):
    if check.projected is not None:
        current = meta.get("best_projected_usdt")
        meta["best_projected_usdt"] = max(current, check.projected) if current is not None else check.projected
    if check.eta is not None:
        current = meta.get("min_eta_minutes")
        meta["min_eta_minutes"] = min(current, check.eta) if current is not None else check.eta
    if check.projected is not None and check.required_net is not None:
        gap = check.projected - check.required_net
        prior = meta.get("best_margin_to_target_usdt")
        if prior is None or gap > prior:
            meta.update(best_margin_to_target_usdt=gap, required_net_at_best_margin_usdt=check.required_net,
                        projected_at_best_margin_usdt=check.projected)


def monitor(args, state, expiry, predictor, pool, lots):
    started = _now_ms()
    scanning_until = entry_deadline(args, started)
    # Keep daily checkpoints small. The trading loop still runs every half-second.
    sample_interval = 30_000 if scanning_until - started > 360 * MINUTE_MS else 5_000
    hard_end = scanning_until + HORIZON + MINUTE_MS
    # Independent paper accounts for the two policies, fed by identical captured books.
    rules = {rule: (rule, args.policy) for rule in args.only}
    if args.compare_baseline:
        rules.update({f"{rule}/control": (rule, FIRST_NET_POLICY) for rule in args.only})
    lanes = {name: PaperLane(args.capital) for name in rules}
    meta = {name: {"policy": PULLBACK_BRACKET_POLICY if name == "9" and predictor.ema_mode != "legacy" else policy}
            for name, (_, policy) in rules.items()}
    coverage = []
    sample_sets = predictor.paths if predictor.ema_mode in ("calibrated", "chart") else predictor.samples
    samples = {key[1]: {str(side): len(rows) for side, rows in data.items()} for key, data in sample_sets.items()}
    next_report = next_sample = 0
    next_seed_retry = started + 60_000
    settlements = {}
    settlement_job = None
    next_settlement_check = 0
    seeds = {}
    need_perps = bool({"9", "41"} & set(args.only))
    intervals = [interval for rule, interval in (("41", 1), ("9", 5)) if rule in args.only]
    if need_perps:
        seeds = {(key, interval): pool.submit(history, key, interval) for key in (BTC, ETH) for interval in intervals}
    print(f"LIVE {utc(started)} until {utc(scanning_until)}; expiry={expiry}; {format_status(lanes)}", flush=True)
    tick = monotonic()
    status = {}
    try:
        while True:
            for key, job in list(seeds.items()):
                if job.done():
                    try:
                        state.bootstrap(*key, job.result())
                    except (OSError, RuntimeError, ValueError) as exc:
                        print(f"warmup {key}: {str(exc)[:160]}", flush=True)
                    seeds.pop(key)
            now, books, rates, status, bars, marks = state.frame(include_history=need_perps)
            predictor.refresh(now, bars, args.only)
            if need_perps and now >= next_seed_retry:
                next_seed_retry = now + 60_000
                for key in (BTC, ETH):
                    for interval in intervals:
                        step = interval * MINUTE_MS
                        series = bars.get((key, interval), {})
                        boundary = now // step * step
                        lookback = PAIR_LOOKBACK if interval == 1 else 30
                        missing = any(at not in series for at in range(boundary - (lookback + 1) * step, boundary - step, step))
                        if (key, interval) not in seeds and missing:
                            seeds[key, interval] = pool.submit(history, key, interval)
            if settlement_job is not None and settlement_job.done():
                try:
                    price = settlement_job.result()
                    if price is not None:
                        settlements[expiry.symbol] = price
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"settlement pending: {str(exc)[:160]}", flush=True)
                settlement_job = None
            if (expiry and now >= expiry.at and expiry.symbol not in settlements and settlement_job is None
                    and now >= next_settlement_check
                    and any(lanes[name].active for name, (rule, _) in rules.items() if rule == "44")):
                settlement_job = pool.submit(delivery, expiry)
                next_settlement_check = now + 10_000

            for name, lane in lanes.items():
                rule, policy = rules[name]
                lane.advance(books, settlements, now, marks)
                if now < scanning_until:
                    sizing = Sizing(lane.balance, lane.capital.leverage, lots)
                    if rule == "41":
                        check = pair_check(predictor.fit, books, rates, now, sizing, policy=policy)
                    elif rule == "9":
                        check = choose_pullback(predictor, books, rates, now, sizing, policy=policy,
                                                legacy_control=name.endswith("/control"))
                    else:
                        check = carry_check(expiry, books, now, sizing, policy=policy)
                    lane.consider(check, now, True)
                    track(meta[name], check)
            if now >= next_sample:
                next_sample = now + sample_interval
                coverage.append({"at": now, "pair_model_ready": predictor.fit is not None, "books": {
                    f"{key[0]}/{key[1]}": {"at": book.at, "bid": book.bids[0][0], "ask": book.asks[0][0]}
                    for key, book in books.items() if 0 <= now - book.at <= BOOK_AGE}})
            if now >= next_report:
                next_report = now + 30_000
                save(args.output, started, scanning_until, sample_interval, expiry, meta, lanes, coverage, samples,
                     status, policy=args.policy, ema_mode=predictor.ema_mode)
                print(f"{utc(now)} {format_status(lanes)}; feed={status}", flush=True)
            if now >= hard_end or (now >= scanning_until and all(lane.active is None for lane in lanes.values())):
                break
            tick = max(tick + 0.5, monotonic())
            sleep(max(0, tick - monotonic()))
    finally:
        save(args.output, started, scanning_until, sample_interval, expiry, meta, lanes, coverage, samples, status,
             policy=args.policy, ema_mode=predictor.ema_mode, finished=_now_ms())
    print(f"DONE {args.output} {format_status(lanes)}", flush=True)


def main():
    from PySide6.QtCore import QCoreApplication

    parser = ArgumentParser(description=__doc__)
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--minutes", type=float, default=20, help="duration of scanning for new entries")
    window.add_argument("--until", type=parse_end_time, help="time to stop scanning for new entries (ISO with timezone)")
    parser.add_argument("--only", nargs="+", choices=("41", "44", "9"), default=["41", "44", "9"])
    parser.add_argument("--output", type=Path, help="journal path (default uses a UTC timestamp)")
    parser.add_argument("--history-dir", type=Path, default=OUTPUT / "inputs", help="cache for closed Bybit candles")
    parser.add_argument("--balance", default=str(CapitalSettings.balance), help="starting virtual USDT per strategy")
    parser.add_argument("--leverage", default=CapitalSettings.leverage, help="isolated futures leverage")
    parser.add_argument("--policy", choices=(COST_POLICY, TRAILING_POLICY), default=COST_POLICY,
                        help="entry and exit rules for the main portfolio")
    parser.add_argument("--ema-mode", choices=("legacy", "calibrated", "chart", "candles"), default="legacy",
                        help="Strategy #9: original EMA, stop-aware EMA, EMA with chart context, or candles alone")
    parser.add_argument("--compare-baseline", action="store_true", help="run the previous first-net-profit rule on the same quotes")
    parser.add_argument("--notify", action="store_true", help="send a desktop notification when the run ends")
    args = parser.parse_args()
    try:
        if args.until is None and not 0 < args.minutes <= 24 * 60:
            raise ValueError("The entry window must be positive and at most 1440 minutes.")
        entry_deadline(args, _now_ms())
        args.capital = CapitalSettings(args.balance, args.leverage)
    except ValueError as exc:
        parser.error(str(exc))
    if args.output is None:
        args.output = OUTPUT / f"live-15m-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.json"
    qt_app = QCoreApplication([])
    state = LiveState()
    with ThreadPoolExecutor(max_workers=6) as pool:
        expiry = nearest_expiry(_now_ms()) if "44" in args.only else None
        calibration = calibration_history(pool, args.history_dir, (BTC, ETH), _now_ms()) if "9" in args.only else {}
        predictor = Predictor(calibration, args.ema_mode)
        trade_carry = expiry and expiry.at <= entry_deadline(args, _now_ms()) + HORIZON
        need_perps = bool({"9", "41"} & set(args.only))
        linear = [key[1] for key in (BTC, ETH) if need_perps]
        if expiry and trade_carry:
            linear.append(expiry.symbol)
        streams = [PublicStream(state, "linear", linear, perp_context=need_perps)] if linear else []
        if trade_carry:
            streams.append(PublicStream(state, "spot", [SPOT_BTC[1]]))
        keys = [("linear", symbol) for symbol in linear]
        if trade_carry:
            keys.append(SPOT_BTC)
        requests = {key: pool.submit(instrument_lot, *key) for key in keys}
        lots = {key: job.result() for key, job in requests.items()}
        for stream in streams:
            stream.worker.start()
        try:
            monitor(args, state, expiry, predictor, pool, lots)
        finally:
            for stream in streams:
                stream.stop.set()
            for stream in streams:
                stream.worker.join(timeout=9)
    if args.notify and (notifier := which("notify-send")):
        run([notifier, "--app-name=Codex", "Онлайн-тест Bybit завершён", str(args.output)], check=False)


if __name__ == "__main__":
    main()
