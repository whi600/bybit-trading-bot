"""One-click local preparation and repeatable CPU checks for Qwen."""

from __future__ import annotations

import argparse
import json
import math
import signal
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .engine import RiskSettings, SYMBOLS
from .knowledge import Knowledge
from .model_provider import CARDS, PROMPT_VERSION
from .qwen import MODEL_VERSION, LlamaServer, QwenProvider
from .qwen_assets import prepare
from .runtime import DEFAULT_DATA


def _example(change, trend, *, fresh=True, spread=2.0, imbalance=.3, history=True, atr=42):
    return {"fresh": fresh, "age_ms": 250 if fresh else 12_000, "price": 10_000,
            "bid": 10_000 - spread / 2, "ask": 10_000 + spread / 2,
            "spread_bps": spread, "indicators": {"history_ready": history, "ema_9": 10_000 + trend * 30,
                                                  "ema_21": 10_000, "return_5m_pct": change,
                                                  "atr_14": atr, "rsi_14": 52 + trend * 10,
                                                  "volume_ratio": 1.4, "book_imbalance": imbalance}}


def cases():
    return (
        ("Тренд в обе стороны", _example(.25, 1), _example(-.24, -1), ("LONG", "SHORT")),
        ("Конфликт EMA", _example(.21, -1), _example(.23, 1), (None, "LONG")),
        ("Слабый импульс", _example(.04, 1), _example(-.31, -1), (None, "SHORT")),
        ("Старые данные", _example(-.29, -1, fresh=False), _example(.24, 1), ("WAIT", "LONG")),
        ("Дорогой спред", _example(-.25, -1), _example(.27, 1, spread=17.0), ("SHORT", "LONG")),
        ("Мало закрытых свечей", _example(.20, 1, history=False), _example(-.18, -1), ("WAIT", "SHORT")),
        ("Издержки близки к диапазону", _example(.18, 1, spread=7.5, atr=8), _example(-.22, -1), (None, "SHORT")),
    )


def benchmark(runner, progress=print) -> dict:
    knowledge = Knowledge(CARDS)
    risk = RiskSettings()
    providers = {"with_knowledge": QwenProvider(runner, risk=risk, knowledge=knowledge),
                 "without_knowledge": QwenProvider(runner, risk=risk, knowledge=None)}
    progress("Загрузка модели в оперативную память…")
    clock = time.monotonic()
    runner.warm()
    cold_seconds = time.monotonic() - clock
    variants = {key: [] for key in providers}
    for index, (name, btc, eth, expected) in enumerate(cases()):
        # Alternate order so CPU cache warmup is not assigned to one variant systematically.
        order = tuple(providers) if index % 2 == 0 else tuple(reversed(providers))
        for variant in order:
            caption = "с базой" if variant == "with_knowledge" else "без базы"
            progress(f"Проверка {index + 1}/{len(cases())} · {name} · {caption}")
            started = time.monotonic()
            row = {"case": name, "expected": list(expected), "actions": None, "error": None, "matches": 0}
            try:
                result = providers[variant].decide(dict(zip(SYMBOLS, (btc, eth), strict=True)))
                row["actions"] = [result[symbol].action for symbol in SYMBOLS]
                row["matches"] = sum(right is not None and left == right
                                     for left, right in zip(row["actions"], expected, strict=True))
                row["explanations"] = {symbol: {"reason": decision.reason, "evidence": decision.evidence}
                                       for symbol, decision in result.items()}
            except (ValueError, RuntimeError, OSError) as exc:
                row["error"] = str(exc)
            variants[variant].append({**row, "seconds": round(time.monotonic() - started, 3)})
    report = {"model": MODEL_VERSION, "prompt_version": PROMPT_VERSION,
              "utc": datetime.now(timezone.utc).isoformat(), "cold_seconds": round(cold_seconds, 3),
              "knowledge_version": knowledge.version, "paired_scenarios": len(cases()), "scenarios_are_synthetic": True,
              "variants": {}}
    for variant, rows in variants.items():
        times = sorted(row["seconds"] for row in rows)
        report["variants"][variant] = {"rows": rows, "median_seconds": statistics.median(times),
                                        "p95_seconds": times[math.ceil(.95 * len(times)) - 1],
                                        "matched_actions": sum(row["matches"] for row in rows),
                                        "actions_total": sum(expectation is not None for row in rows
                                                             for expectation in row["expected"]),
                                        "within_60_seconds": sum(row["seconds"] <= 60 and row["error"] is None for row in rows)}
    return report


def _interrupted(signum, frame):
    raise KeyboardInterrupt


def main() -> int:
    parser = argparse.ArgumentParser(description="Установка и проверка локальной Qwen3.5-9B")
    parser.add_argument("action", choices=("prepare", "benchmark", "setup"))
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    args = parser.parse_args()
    root = args.data_dir.resolve() / "model"
    signal.signal(signal.SIGTERM, _interrupted)
    try:
        if args.action in ("prepare", "setup"):
            prepare(root)
        if args.action in ("benchmark", "setup"):
            runner = LlamaServer(root)
            try:
                report = benchmark(runner)
            finally:
                runner.close()
            latest = root / "benchmark.json"
            pending = root / "benchmark.json.part"
            pending.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            pending.replace(latest)
            with_kb, without_kb = (report["variants"][key] for key in ("with_knowledge", "without_knowledge"))
            print(f"С базой: {with_kb['matched_actions']}/{with_kb['actions_total']}, P95 {with_kb['p95_seconds']:.1f} с. "
                  f"Без базы: {without_kb['matched_actions']}/{without_kb['actions_total']}, P95 {without_kb['p95_seconds']:.1f} с. "
                  f"С базой до 60 с: {with_kb['within_60_seconds']}/{len(cases())} циклов.")
    except KeyboardInterrupt:
        print("Остановлено. Частично загруженный файл можно докачать.")
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Ошибка: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
