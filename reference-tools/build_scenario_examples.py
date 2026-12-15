"""Rebuild illustrative cards from the locally archived public Bybit candles."""

import gzip
import json
from collections import defaultdict
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terminal.engine import SYMBOLS
from terminal.strategy import PythonStrategy
from terminal.experience import ScenarioBook

STEP = 300_000
APPROX_COST_BPS = 13


def examples(directory):
    strategy = PythonStrategy(book=ScenarioBook(include_examples=False))
    groups = defaultdict(list)
    for symbol in SYMBOLS:
        path = directory / f"live15-{symbol}-linear-5.json.gz"
        with gzip.open(path, "rt") as stream:
            raw = json.load(stream)
        bars = [dict(zip(("time", "open", "high", "low", "close", "volume"), row[:6]), confirmed=True)
                for row in raw]
        for index in range(strategy.window_size, len(bars) - 2):
            at = bars[index]["time"]
            setup, _ = strategy.classify(bars[index - strategy.window_size:index], at)
            following = bars[index:index + 3]
            if setup is None or [bar["time"] for bar in following] != [at, at + STEP, at + 2 * STEP]:
                continue
            action = "LONG" if setup.direction > 0 else "SHORT"
            entry = following[0]["open"]
            exit_price = following[-1]["close"]
            gross = 10_000 * setup.direction * (exit_price - entry) / entry
            net = gross - APPROX_COST_BPS
            group = symbol, setup.kind, action, net > 0
            groups[group].append({
                "id": f"{symbol}-{setup.kind}-{action}-{at}",
                "symbol": symbol, "scenario": setup.kind, "action": action,
                "signal_at_ms": at, "outcome_at_ms": at + 3 * STEP,
                "boundary": setup.boundary, "signal_close": setup.close, "structural_stop": setup.stop,
                "relative_volume": round(setup.relative_volume, 4),
                "prior_move_ranges": round(setup.prior_move_ranges, 4),
                "next_open": entry, "close_after_15m": exit_price,
                "gross_bps": round(gross, 3), "approx_net_bps": round(net, 3),
            })
    return sorted((group[i * len(group) // min(len(group), 3)]
                   for group in groups.values() for i in range(min(len(group), 3))),
                  key=lambda card: (card["signal_at_ms"], card["id"]))


if __name__ == "__main__":
    rows = examples(ROOT / "data" / "strategy-catalog" / "inputs")
    document = {
        "source": "https://bybit-exchange.github.io/docs/v5/market/kline",
        "category": "linear", "interval_minutes": 5,
        "selection": "До трёх разнесённых во времени примеров из каждой группы инструмент × сценарий × направление × знак результата.",
        "outcome": "Справочная разница между открытием следующей свечи и закрытием через 15 минут. Условные издержки 13 б.п.; без стакана, стопа, цели и подтверждения входа. Подборка не измеряет долю успешных сделок.",
        "examples": rows,
    }
    (ROOT / "knowledge" / "bybit-scenario-examples.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Создано карточек по историческим свечам Bybit: {len(rows)}")
