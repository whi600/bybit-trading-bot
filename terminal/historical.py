"""Run a fixed baseline against recorded top-of-book snapshots without look-ahead."""

from __future__ import annotations

import argparse
import json
import sqlite3
from bisect import bisect_left, bisect_right
from datetime import datetime
from itertools import accumulate
from pathlib import Path

from .capital import CapitalSettings
from .engine import MAX_QUOTE_AGE_MS, SYMBOLS, Decision, Engine
from .market import MarketArchive

BUCKET_MS = 5_000
SAMPLE_OFFSET_MS = BUCKET_MS // 2
MAX_EVALUATION_MS = 12 * 60 * 60 * 1000
WARMUP_MS = 5 * 60 * 1000
DEFAULT_ARCHIVE = Path(__file__).resolve().parent.parent / "data" / "bybit-market.sqlite3"


class HistoricalMarket:
    def __init__(self, bars: dict[str, list[dict]], start: int) -> None:
        self.now = start
        self._bars = {symbol: sorted(bars[symbol], key=lambda bar: bar["time"]) for symbol in SYMBOLS}
        self._released_at = {
            symbol: list(accumulate((max(bar["time"] + BUCKET_MS, bar["received_at"]) for bar in series), max))
            for symbol, series in self._bars.items()
        }
        self._times = {symbol: [bar["ts"] for bar in series] for symbol, series in self._bars.items()}

    def clock(self) -> int:
        return self.now

    def _last(self, symbol: str, at: int) -> dict | None:
        index = bisect_right(self._released_at[symbol], at) - 1
        return self._bars[symbol][index] if index >= 0 else None

    def snapshot(self, symbol: str) -> dict:
        current = self._last(symbol, self.now)
        result = {"symbol": symbol, "source": "archive", "ts": None, "fresh": False}
        if current is None:
            return result
        age = self.now - current["ts"]
        result.update({"ts": current["ts"], "exchange_ts": current["ts"], "age_ms": age,
                       "fresh": 0 <= age <= MAX_QUOTE_AGE_MS,
                       "bid": current["bid"], "ask": current["ask"], "price": current["price"],
                       "spread": current["ask"] - current["bid"]})
        reference_time = self.now - WARMUP_MS
        reference = self._last(symbol, reference_time)
        if reference and reference_time - reference["ts"] <= MAX_QUOTE_AGE_MS:
            result["return_5m_pct"] = 100 * (current["price"] / reference["price"] - 1)
        return result

    def health(self) -> dict:
        return {"source": "archive", "status": "archive", "fresh": all(self.snapshot(symbol)["fresh"] for symbol in SYMBOLS)}

    def quotes(self, symbol: str, since_ms: int, until_ms: int) -> list[dict]:
        first = bisect_left(self._times[symbol], since_ms)
        last = min(bisect_right(self._times[symbol], until_ms), bisect_right(self._released_at[symbol], self.now))
        return self._bars[symbol][first:last]


class FixedBaseline:
    name = "historical-momentum-baseline"

    def decide(self, snapshots: dict[str, dict]) -> dict[str, Decision]:
        return {symbol: self._evaluate(snapshot) for symbol, snapshot in snapshots.items()}

    @staticmethod
    def _evaluate(snapshot: dict) -> Decision:
        change = snapshot.get("return_5m_pct")
        if change is None or abs(change) < 0.12:
            return Decision("WAIT", "Фиксированный порог импульса не достигнут или истории недостаточно")
        direction = 1 if change > 0 else -1
        return Decision(
            "LONG" if direction > 0 else "SHORT", "Контрольный алгоритм пятиминутного импульса",
            evidence=(f"Изменение за 5 минут: {change:+.3f}%",),
        )


def _evaluation_window(start: int, end: int) -> tuple[int, int]:
    # Leave time for the last quote in a completed bucket to reach the recorder.
    first = ((start - SAMPLE_OFFSET_MS + BUCKET_MS - 1) // BUCKET_MS) * BUCKET_MS + SAMPLE_OFFSET_MS
    stop_entry_at = end - BUCKET_MS
    if first >= stop_entry_at or end - start > MAX_EVALUATION_MS:
        raise ValueError("Выбери интервал до 12 часов хотя бы с одним полным интервалом котировок.")
    return first, stop_entry_at


def evaluate(bars: dict[str, list[dict]], start: int, end: int, *, capital: CapitalSettings | None = None) -> dict:
    first, stop_entry_at = _evaluation_window(start, end)
    if not all(len(bars.get(symbol, [])) >= 2 for symbol in SYMBOLS):
        raise ValueError("Нужны сохранённые котировки по обоим контрактам.")
    market = HistoricalMarket(bars, start)
    capital = capital or CapitalSettings()
    engine = Engine(market, ":memory:", FixedBaseline(), clock_ms=market.clock, synchronous_provider=True, capital=capital)
    seen_cycles: dict[str, int] = {}
    entirely_fresh = 0
    steps = 0
    sessions = []
    session = None
    try:
        for market.now in range(first, end + 1, BUCKET_MS):
            steps += 1
            entirely_fresh += market.health()["fresh"]
            if session and market.now >= min(stop_entry_at, session["ends_at"]):
                engine.stop_session(session["id"])
                session = None
            if session is None and market.now < stop_entry_at:
                session = engine.start_session()
                sessions.append(session["id"])
            engine.tick()
            if session is None:
                continue
            current = engine.session(session["id"])
            if seen_cycles.get(session["id"], 0) == current["cycle_count"]:
                continue
            seen_cycles[session["id"]] = current["cycle_count"]
            signals = engine.list_signals(session["id"], limit=len(SYMBOLS))
            for signal in sorted(signals, key=lambda item: item["symbol"]):
                if signal["status"] == "ACTIVE":
                    engine.confirm_entry(signal["id"])
                    break
        market.now = end
        engine.tick()
        stats = engine.stats()
        return {"algorithm": FixedBaseline.name, "source": "bybit-recorded-quote-bars", "from_ms": start,
                "to_ms": end, "quote_resolution_ms": BUCKET_MS, "sample_offset_ms": SAMPLE_OFFSET_MS,
                "paper_capital": {"balance_usdt": float(capital.balance), "leverage": capital.leverage},
                "simulated_auto_confirm": True,
                "fresh_pair_fraction": entirely_fresh / steps if steps else 0, "sessions": len(sessions),
                "stats": stats, "wait_reference": {"net_pnl": 0, "closed_trades": 0},
                "session_stats": [engine.stats(session_id) for session_id in sessions]}
    finally:
        engine.close()


def _parse_timestamp(text: str) -> int:
    timestamp = datetime.fromisoformat(text)
    if timestamp.tzinfo is None:
        raise ValueError("Время должно содержать часовой пояс, например 2026-11-18T18:00:00Z.")
    return int(timestamp.timestamp() * 1000)


def main() -> None:
    parser = argparse.ArgumentParser(description="Историческая проверка фиксированного правила на архиве Bybit.")
    parser.add_argument("--database", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--from", dest="start", required=True, metavar="ISO_TIME")
    parser.add_argument("--to", dest="end", required=True, metavar="ISO_TIME")
    parser.add_argument("--balance", default=str(CapitalSettings.balance), help="виртуальный стартовый баланс в USDT")
    parser.add_argument("--leverage", default=CapitalSettings.leverage, help="расчётное плечо фьючерсов")
    args = parser.parse_args()
    try:
        start, end = _parse_timestamp(args.start), _parse_timestamp(args.end)
        _evaluation_window(start, end)
        archive = MarketArchive(args.database, read_only=True)
        bars = {symbol: archive.read_quote_bars(symbol, start - WARMUP_MS - MAX_QUOTE_AGE_MS, end, 10_000)
                for symbol in SYMBOLS}
        report = evaluate(bars, start, end, capital=CapitalSettings(args.balance, args.leverage))
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    except (ValueError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f"Проверка не запущена: {exc}\n")


if __name__ == "__main__":
    main()
