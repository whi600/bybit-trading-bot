"""Check structural stop distance, retest confirmation and trend alignment in paper replays."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import gzip
from heapq import merge
import json
from pathlib import Path
import sqlite3

from replay_python_rules import (
    DATA, PROJECT, STEP, STRATEGY, SYMBOLS, Lane, RiskSettings, candles, quotes, timestamp,
)

RESULTS = PROJECT / "data" / "python-rules"
RECORDING = RESULTS / "followup-recorded.json.gz"
ARCHIVE = DATA.parent / "bybit-market.sqlite3"
START = datetime(2026, 11, 23, 8, 15, tzinfo=timezone.utc)
END = datetime(2026, 11, 24, 4, tzinfo=timezone.utc)
VARIANTS = ("current", "breakout", "retest", "trend", "wider_stop", "trend_retest", "retest_wider_stop")


def millis(value):
    return int(value.timestamp() * 1000)


def capture(output):
    if output.exists():
        with gzip.open(output, "rt", encoding="utf-8") as stream:
            return json.load(stream)
    start, end = millis(START), millis(END)
    with closing(sqlite3.connect(ARCHIVE.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        bars = db.execute(
            "SELECT symbol,time,open,high,low,close,volume FROM candles "
            "WHERE interval='5' AND time>=? AND time<? ORDER BY time,symbol",
            (start - STRATEGY.window_size * STEP, end)).fetchall()
        events = db.execute(
            "SELECT time,received_at,close_ts,symbol,bid,ask FROM quote_bars "
            "WHERE time>=? AND time<? ORDER BY time,symbol", (start, end)).fetchall()
    available = []
    for bucket, received, exchange, symbol, buy, sell in events:
        at = max(bucket + 5_000, received)
        bid, ask = float(buy), float(sell)
        if start <= at < end and 0 <= at - exchange <= 10_000 and bid < ask:
            available.append((at, symbol, bid, ask))
    if not bars or not available:
        raise ValueError("Записанный поток Bybit пуст")
    recording = {"from": START.isoformat(), "until": END.isoformat(),
                 "bars": bars, "quotes": sorted(available)}
    output.parent.mkdir(exist_ok=True, parents=True)
    with gzip.open(output, "xt", encoding="utf-8") as stream:
        json.dump(recording, stream, separators=(",", ":"))
    return recording


class Retests:
    def __init__(self):
        self.state = {}

    def confirm(self, symbol, setup, bid, ask):
        if setup is None or setup.kind != "breakout":
            self.state.pop(symbol, None)
            return None
        key, touched, invalid = self.state.get(symbol, (None, False, False))
        if key != setup.key:
            touched = invalid = False
        signed = setup.direction * ((bid + ask) / 2 - setup.boundary) / setup.typical_range
        invalid |= signed < -.20
        touched |= signed <= .15
        self.state[symbol] = (setup.key, touched, invalid)
        side = bid if setup.direction > 0 else ask
        away = setup.direction * (side - setup.boundary) / setup.typical_range
        return setup if touched and not invalid and away >= .20 else None


def evaluate(events, bars, end, slip):
    lanes = {name: Lane("both" if name == "current" else "breakout", RiskSettings(slippage_bps=Decimal(slip)))
             for name in VARIANTS}
    count = Counter()
    cached = {}
    retest = Retests()
    try:
        for at, symbol, bid, ask in events:
            if at >= end:
                break
            count[symbol] += 1
            boundary = at // STEP * STEP
            prev = cached.get(symbol)
            if prev is None or prev[0] != boundary:
                window = [bars[symbol].get(t) for t in range(boundary - STRATEGY.window_size * STEP, boundary, STEP)]
                setup = trend = wider = None
                if all(window):
                    setup, _ = STRATEGY.classify(window, at)
                    if setup and setup.kind == "breakout":
                        prior_move = setup.direction * (window[-2]["close"] - window[-8]["close"])
                        trend = setup if prior_move >= .75 * setup.typical_range else None
                        wider = replace(setup, stop=setup.boundary - setup.direction * .5 * setup.typical_range)
                prev = cached[symbol] = boundary, setup, trend, wider
            _, setup, trend, wider = prev
            confirmed = retest.confirm(symbol, setup, bid, ask)
            options = (setup, setup, confirmed, trend, wider,
                       trend if confirmed else None, wider if confirmed else None)
            for lane, option in zip(lanes.values(), options, strict=True):
                lane.observe(at, symbol, bid, ask, boundary, option, None)
        result = {}
        for name, lane in lanes.items():
            durations = sorted((t["exit_at"] - t["entry_at"]) / 1000
                               for t in lane.closed if t["exit"] == "SL" and not t["gap"])
            result[name] = {**lane.summary(end), "stops_in_3_minutes": sum(t <= 180 for t in durations)}
        return {"observations": dict(count), "slippage_bps_per_side": slip, "results": result}
    finally:
        for lane in lanes.values():
            lane.engine.close()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--recording", type=Path, default=RECORDING)
    parser.add_argument("--output", type=Path, default=RESULTS / "followup.json")
    args = parser.parse_args()
    recording = capture(args.recording)
    result = {"rules": STRATEGY.knowledge_version, "reward_risk": 3, "funding": False,
              "retest": {"touch_fraction": .15, "max_return_inside": .20, "bounce_fraction": .20,
                         "window": "only the candle immediately following the breakout"},
              "trend": {"minutes_excluding_signal": 30, "range_multiple": .75},
              "wider_stop": {"stop_buffer_ranges": .5},
              "initial_sections": {}, "recorded_section": {}}
    closing_bars = {symbol: candles(symbol) for symbol in SYMBOLS}
    for first, last in (("2026-11-14", "2026-11-21"), ("2026-11-21", "2026-11-23")):
        a, b = date.fromisoformat(first), date.fromisoformat(last)
        runs = []
        for slip in (1, 2):
            run = evaluate(merge(*(quotes(s, a, b) for s in SYMBOLS)), closing_bars, timestamp(b), slip)
            runs.append(run)
            print(first, last, slip, [(n, stats["closed"], stats["net_usdt"])
                                      for n, stats in run["results"].items()], flush=True)
        result["initial_sections"][f"{first}/{last}"] = runs
    for symbol, at, opening, high, low, close, volume in recording["bars"]:
        closing_bars[symbol][at] = {"time": at, "open": float(opening), "high": float(high),
                                    "low": float(low), "close": float(close), "volume": float(volume),
                                    "confirmed": True}
    result["recorded_section"] = {"from": recording["from"], "until": recording["until"], "runs": []}
    for slip in (1, 2):
        run = evaluate(recording["quotes"], closing_bars, millis(END), slip)
        result["recorded_section"]["runs"].append(run)
        print("recorded", slip, [(n, stats["closed"], stats["net_usdt"])
                                for n, stats in run["results"].items()], flush=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
