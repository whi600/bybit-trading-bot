"""Compare immediate and confirmed range-rejection entries with untimed 3:1 exits."""

from argparse import ArgumentParser
from bisect import bisect_left
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from statistics import median

from replay_python_rules import STRATEGY
from strategy_signals import Signal
from strategy_tournament import (
    DELAY_MS, MAX_QUOTE_AGE_MS, PERIODS, ROOT, STEP, SYMBOLS, Engine, HistoryMarket,
    Profile, RiskSettings, Tape, candles, parse_funding, quotes, recorded, replay_trade,
    result_stats, timestamp,
)

DURATION_MS = 60_000
MIN_MOVE = .1
MIN_SAMPLE = 40
PROFILE = Profile("3:1", "3", 1.0)
VARIANTS = {
    "immediate": "Вход сразу",
    "hold": "Уровень удержался 60 секунд",
    "hold_move": "Удержание и движение от уровня",
}
REASONS = {
    "no_open_quote": "Нет свежей котировки после сигнала",
    "confirmation_gap": "Разрыв котировок в минутном наблюдении",
    "level_broken": "Котировка вернулась за уровень",
    "no_fill_quote": "Нет свежей котировки для входа",
    "not_confirmed": "Котировка вне допуска текущих правил",
    "insufficient_move": "Движение за минуту меньше 0,1 обычного диапазона",
    "risk_rejected": "Стоп, спред или сумма риска вне допустимых параметров",
}


def setups(bars, start, end):
    for symbol in SYMBOLS:
        table = bars[symbol]
        for at in range((start + STEP - 1) // STEP * STEP, end, STEP):
            window = [table.get(t) for t in range(at - STRATEGY.window_size * STEP, at, STEP)]
            if not all(window):
                continue
            setup, _ = STRATEGY.classify(window, at)
            if setup and setup.kind == "failed_breakout":
                signal = Signal(at, symbol, setup.direction, setup.close, setup.typical_range,
                                setup.boundary, setup.stop)
                yield signal, setup, window[-1]


def midpoint(tape, i):
    return (tape.bids[i] + tape.asks[i]) / 2


def holds_level(tape, signal, i):
    protected = tape.bids[i] if signal.side > 0 else tape.asks[i]
    return signal.side * (protected - signal.level) > 0


def fresh_index(tape, at, end):
    i = bisect_left(tape.times, at)
    return i if i < len(tape.times) and tape.times[i] < end and tape.times[i] - at <= MAX_QUOTE_AGE_MS else None


def choices(tape, signal, setup, end):
    observed = {}
    fills = dict.fromkeys(VARIANTS)
    rejected = {}

    immediate = fresh_index(tape, signal.at + DELAY_MS, end)
    if immediate is None or tape.times[immediate] - signal.at > MAX_QUOTE_AGE_MS:
        rejected["immediate"] = "no_fill_quote"
    elif STRATEGY.confirm(setup, {**tape.quote(immediate), "fresh": True}).action == "WAIT":
        rejected["immediate"] = "not_confirmed"
    else:
        fills["immediate"] = immediate

    first = fresh_index(tape, signal.at, end)
    if first is None:
        return fills, {**rejected, "hold": "no_open_quote", "hold_move": "no_open_quote"}, observed
    observed["first"] = {"at": tape.times[first], **tape.quote(first)}
    last = fresh_index(tape, signal.at + DURATION_MS, end)
    if last is None or tape.has_gap(first, last):
        return fills, {**rejected, "hold": "confirmation_gap", "hold_move": "confirmation_gap"}, observed
    observed["confirmed"] = {"at": tape.times[last], **tape.quote(last)}
    move = signal.side * (midpoint(tape, last) - midpoint(tape, first)) / signal.atr
    observed["signed_move_ranges"] = round(move, 6)
    broken = next((i for i in range(first, last + 1) if not holds_level(tape, signal, i)), None)
    if broken is not None:
        observed["level_broken_at"] = tape.times[broken]
        return fills, {**rejected, "hold": "level_broken", "hold_move": "level_broken"}, observed

    index = fresh_index(tape, tape.times[last] + DELAY_MS, end)
    if index is None or tape.has_gap(last, index):
        reason = "no_fill_quote"
    elif not all(holds_level(tape, signal, i) for i in range(last + 1, index + 1)):
        reason = "level_broken"
    elif STRATEGY.confirm(setup, {**tape.quote(index), "fresh": True}).action == "WAIT":
        reason = "not_confirmed"
    else:
        fills["hold"] = index
        if move >= MIN_MOVE:
            fills["hold_move"] = index
        else:
            rejected["hold_move"] = "insufficient_move"
        return fills, rejected, observed
    return fills, {**rejected, "hold": reason, "hold_move": reason}, observed


def completed(trade):
    return trade and not trade["gap"] and trade["exit"] != "WINDOW_END_MARK"


def metrics(trades):
    durations = [(t["exit_at"] - t["entry_at"]) / 60_000 for t in trades if completed(t)]
    return {**result_stats(trades),
            "median_minutes": round(median(durations), 2) if durations else None,
            "entered": len(trades)}


def portfolio(rows, name):
    available = 0
    traded = []
    for trade in sorted((r["trades"][name] for r in rows if r["trades"][name]),
                        key=lambda t: (t["entry_at"], t["symbol"])):
        if trade["entry_at"] < available:
            continue
        traded.append(trade)
        if trade["exit"] == "WINDOW_END_MARK":
            break
        available = trade["exit_at"] + 1
    return traded


def summarize(rows, names):
    result = {}
    for name in names:
        trades = portfolio(rows, name)
        rejected = Counter(row["rejected"][name] for row in rows if name in row["rejected"])
        eligible = sum(row["trades"][name] is not None for row in rows)
        summary = {**metrics(trades), "opportunities": len(rows), "rejected": dict(rejected),
                   "skipped_while_open": eligible - len(trades)}
        if name != "immediate":
            pairs = [(r["trades"]["immediate"], r["trades"][name]) for r in rows
                     if completed(r["trades"]["immediate"]) and completed(r["trades"][name])]
            vetoed = [r["trades"]["immediate"] for r in rows
                      if completed(r["trades"]["immediate"]) and r["trades"][name] is None]
            summary["paired"] = {
                "count": len(pairs), "baseline": metrics([a for a, _ in pairs]),
                "filtered": metrics([b for _, b in pairs]),
                "net_delta": round(sum(b["net"] - a["net"] for a, b in pairs), 6),
                "median_entry_change_bps": round(median(
                    (b["entry_price"] / a["entry_price"] - 1) * 10_000 * (1 if a["side"] == "LONG" else -1)
                    for a, b in pairs), 3) if pairs else None,
                "vetoed_baseline": metrics(vetoed),
            }
        result[name] = summary
    return result


def period(bars, start, end, streams, funding, names):
    for symbol, (times, _) in funding.items():
        if times[0] > start or times[-1] + 8 * 3600_000 < end:
            raise ValueError(f"Ставки funding не покрывают {symbol}")
    tapes = {s: Tape(row for row in streams[s] if start <= row[0] < end) for s in SYMBOLS}
    if any(not tape.times for tape in tapes.values()):
        raise ValueError("Пустой архив котировок")
    events = [(signal, setup, candle, *choices(tapes[signal.symbol], signal, setup, end))
              for signal, setup, candle in setups(bars, start, end)]
    evaluations = {}
    for slip in (1, 2):
        rows = []
        with closing(Engine(HistoryMarket(), ":memory:", risk=RiskSettings(slippage_bps=Decimal(slip)))) as engine:
            for signal, setup, candle, indices, rejected, observed in events:
                trades = dict.fromkeys(names)
                rejections = {name: reason for name, reason in rejected.items() if name in names}
                for name in names:
                    index = indices[name]
                    if index is None:
                        continue
                    symbol = signal.symbol
                    trade = replay_trade(signal, index, tapes[symbol], funding[symbol], engine, PROFILE, end,
                                         structural_stop=setup.stop)
                    if trade is None:
                        rejections[name] = "risk_rejected"
                    trades[name] = trade
                rows.append({"at": signal.at, "symbol": signal.symbol, "direction": signal.side,
                             "level": signal.level, "typical_range": signal.atr, "candle": candle,
                             "relative_volume": round(setup.relative_volume, 4), "observation": observed,
                             "rejected": rejections, "trades": trades})
        rows.sort(key=lambda row: (row["at"], row["symbol"]))
        evaluations[str(slip)] = {"summary": summarize(rows, names), "signals": rows}
    return {"from": start, "until": end, "quote_counts": {s: len(t.times) for s, t in tapes.items()},
            "slippage": evaluations}


def select(early):
    summaries = [early["slippage"][str(s)]["summary"] for s in (1, 2)]
    candidates = ["hold", "hold_move"]
    enough = [name for name in candidates if min(s[name]["closed"] for s in summaries) >= MIN_SAMPLE]
    pool = enough or candidates
    qualifies = [name for name in pool
                 if all((s[name]["win_rate"] or 0) >= .7 and s[name]["net_marked"] > 0 for s in summaries)]
    chosen = max(qualifies or pool, key=lambda name: min(s[name]["net_marked"] for s in summaries))
    return {"variant": chosen, "enough_early_trades": chosen in enough, "early_target_reached": chosen in qualifies}


def example_rows(early, chosen):
    rows = early["slippage"]["1"]["signals"]
    groups = {"Цель 3:1": [], "Стоп": [], "Минутное условие отсеяло вход": []}
    for row in rows:
        trade = row["trades"][chosen]
        if completed(trade):
            groups["Цель 3:1" if trade["exit"] == "TP" else "Стоп"].append(row)
        elif completed(row["trades"]["immediate"]) and row["rejected"].get(chosen) in (
            "level_broken", "insufficient_move", "not_confirmed",
        ):
            groups["Минутное условие отсеяло вход"].append(row)
    return {label: [rows[i * len(rows) // min(len(rows), 20)] for i in range(min(len(rows), 20))]
            for label, rows in groups.items()}


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "confirmed-rejection")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    bars = {s: candles(s) for s in SYMBOLS}
    latest, last_start, last_end = recorded(bars)
    funding = parse_funding()
    result = {"variants": VARIANTS, "confirmation_ms": DURATION_MS, "minimum_move_ranges": MIN_MOVE,
              "execution_delay_ms": DELAY_MS, "reward_risk": 3, "notional_usdt": 1000,
              "fee_bps_per_side": 5.5, "periods": {}}
    for label, dates in PERIODS.items():
        a, b = map(date.fromisoformat, dates)
        study = period(bars, timestamp(a), timestamp(b), {s: quotes(s, a, b) for s in SYMBOLS}, funding,
                       tuple(VARIANTS))
        result["periods"][label] = study
        if label == "early":
            result["locked"] = select(study)
            chosen = result["locked"]["variant"]
            write_json(args.output / "locked.json", result["locked"])
            write_json(args.output / "examples.json", example_rows(study, chosen))
            print("Locked", result["locked"], flush=True)
        print(label, {n: (v["closed"], v["net_marked"]) for n, v in study["slippage"]["1"]["summary"].items()},
              flush=True)
    streams = {s: [r for r in latest["quotes"] if r[1] == s] for s in SYMBOLS}
    result["periods"]["recorded"] = period(bars, last_start, last_end, streams, funding, tuple(VARIANTS))
    write_json(args.output / "results.json", result)
    write_report(args.output, result)


def utc(at):
    return datetime.fromtimestamp(at / 1000, timezone.utc).strftime("%d.%m %H:%M:%S")


def money(value):
    return f"{value:+.2f}".replace("-", "−").replace(".", ",")


def write_report(output, result):
    locked = result["locked"]["variant"]
    periods = result["periods"]
    names = result["variants"]
    labels = {"early": "Отбор", "later_a": "Поздний I", "later_b": "Поздний II", "recorded": "Запись терминала"}
    report = [
        "# Ложный пробой с минутным подтверждением входа",
        "",
        f"По раннему отрезку зафиксирован вариант **«{names[locked]}»**."
        f" Цель от 70% плюсовых сделок и чистый плюс на раннем отрезке "
        f"{'достигнуты' if result['locked']['early_target_reached'] else 'не достигнуты'}.",
        "",
        "| Отрезок UTC | Проскальзывание, б.п. | Вход | Плюс / закрыто | Итог закрытых, USDT | С оценкой открытых, USDT | Просадка, USDT | Медиана, мин |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for segment, block in periods.items():
        for slip, values in block["slippage"].items():
            for name, stats in values["summary"].items():
                label = f"{labels[segment]} · {utc(block['from'])} – {utc(block['until'])}"
                report.append(f"| {label} | {slip} | {names[name]} | {stats['wins']} / {stats['closed']} | "
                              f"{money(stats['net'])} | {money(stats['net_marked'])} | {stats['drawdown']:.2f} | "
                              f"{stats['median_minutes'] if stats['median_minutes'] is not None else '—'} |")
    report += [
        "", "## Два поздних отрезка вместе", "",
        "| Проскальзывание, б.п. | Вход | Плюс / закрыто | Доля плюсов | Итог с оценкой открытых, USDT |",
        "| ---: | --- | ---: | ---: | ---: |",
    ]
    for slip in ("1", "2"):
        for name in names:
            pair = [periods[segment]["slippage"][slip]["summary"][name] for segment in ("later_a", "later_b")]
            closed, wins = (sum(row[key] for row in pair) for key in ("closed", "wins"))
            net = sum(row["net_marked"] for row in pair)
            rate = f"{wins / closed:.1%}" if closed else "—"
            report.append(f"| {slip} | {names[name]} | {wins} / {closed} | {rate} | {money(net)} |")
    report += [
        "", "## Эффект ожидания на общих сигналах", "",
        "Здесь каждый сигнал с двумя полностью наблюдаемыми исходами считается отдельно. "
        "В основной таблице одновременно доступна одна позиция по двум инструментам.",
        "",
        "| Отрезок | Проскальзывание, б.п. | Пар | Сразу, USDT | После проверки, USDT | Разница, USDT | "
        "Медиана ухудшения входа, б.п. | Отсеянные закрытые входы контроля |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for segment in ("later_a", "later_b", "recorded"):
        for slip, values in periods[segment]["slippage"].items():
            pair = values["summary"][locked]["paired"]
            report.append(f"| {labels[segment]} | {slip} | {pair['count']} | {money(pair['baseline']['net'])} | "
                          f"{money(pair['filtered']['net'])} | {money(pair['net_delta'])} | "
                          f"{pair['median_entry_change_bps'] if pair['median_entry_change_bps'] is not None else '—'} | "
                          f"{pair['vetoed_baseline']['closed']} |")
    report += [
        "", "## Какие входы отсеял выбранный фильтр", "",
        "| Отрезок | Пропуски по уровню | Отсеяны плюсовые входы контроля | Отсеяны убыточные входы контроля |",
        "| --- | ---: | ---: | ---: |",
    ]
    for segment, block in periods.items():
        stats = block["slippage"]["1"]["summary"][locked]
        vetoes = stats["paired"]["vetoed_baseline"]
        report.append(f"| {labels[segment]} | {stats['rejected'].get('level_broken', 0)} | "
                      f"{vetoes['wins']} | {vetoes['losses']} |")
    report += [
        "",
        "Последние два столбца показывают исход немедленного входа, который не состоялся в варианте с фильтром. "
        "Подсчёт включает и прочие причины отказа, а также сигналы, которые пересекались по времени.",
    ]
    report += [
        "", "## Параметры и ограничения", "",
        "Пятиминутный ложный пробой определяется действующими правилами терминала. Учитываем только закрытые свечи. "
        "Минута отсчитывается от закрытия сигнальной свечи. Для роста проверяется bid, для падения ask. "
        "После подтверждения вход идёт с задержкой 2 секунды и повторной проверкой уровня.",
        "",
        "Стоп задан исходным экстремумом с запасом. Цель рассчитывается через движок с учётом издержек "
        "и отношения 3:1. Номинал 1 000 USDT. Комиссия 5,5 б.п. на сторону, спред взят из архива, "
        "учтены проскальзывание и funding. Позиция закрывается по стопу или цели. Открытая к концу отрезка "
        "позиция отмечается отдельно. Сделки с пропусками котировок более 10 секунд исключены из итогов.",
        "",
        "Основная история содержит двухсекундные снимки, последняя запись — пятисекундные агрегаты. "
        "Удержание проверяется по этим снимкам. Архивные даты использовались в предыдущих исследованиях проекта. "
        "Таблица включает обе разновидности фильтра, а вывод о выбранном варианте опирается на зафиксированный ранний выбор.",
        "",
        "[Разбор примеров](EXAMPLES.md) · [Данные и сделки](results.json) · [Зафиксированный выбор](locked.json)",
    ]
    (output / "REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")

    examples = json.loads((output / "examples.json").read_text(encoding="utf-8"))
    notes = ["# Примеры ложных пробоев", "", f"Вариант **«{names[locked]}»**. Все примеры из раннего отрезка.",
             "Числа движения за минуту приведены в долях обычного диапазона свечи. Время UTC.", ""]
    for label, group in examples.items():
        notes += [f"## {label}", "", "| Сигнал | Уровень | Свеча O/H/L/C | Объём к медиане | "
                  "Bid / ask в начале и через минуту | Движение | Вход сразу | После минуты |",
                  "| --- | ---: | --- | ---: | --- | ---: | --- | --- |"]
        for row in group:
            candle = " / ".join(f"{row['candle'][k]:g}" for k in ("open", "high", "low", "close"))
            observed = row["observation"]
            quoted = " → ".join(f"{observed[k]['bid']:g} / {observed[k]['ask']:g}" if k in observed else "—"
                                 for k in ("first", "confirmed"))
            outcomes = []
            for name in ("immediate", locked):
                trade = row["trades"][name]
                if trade:
                    outcomes.append(f"{trade['entry_price']:g} → {trade['exit_price']:g}, "
                                    f"{trade['exit']}, {money(trade['net'])} USDT, "
                                    f"{(trade['exit_at']-trade['entry_at'])/60000:.1f} мин"
                                    + (" · разрыв" if trade["gap"] else ""))
                else:
                    outcomes.append(REASONS[row["rejected"][name]])
            direction = "вверх" if row["direction"] > 0 else "вниз"
            notes.append(f"| {utc(row['at'])} · {row['symbol']} {direction} | {row['level']:g} | "
                         f"{candle} | {row['relative_volume']:.2f}× | {quoted} | "
                         f"{observed.get('signed_move_ranges', '—')} | {outcomes[0]} | {outcomes[1]} |")
        notes.append("")
    (output / "EXAMPLES.md").write_text("\n".join(notes) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
