"""Run a capped paper trial of the terminal strategy on public Bybit data."""

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import shutil
from signal import signal, SIGINT, SIGTERM
from subprocess import run
from threading import Event
from time import monotonic

from .engine import RiskSettings, SYMBOLS, now_ms
from .overnight_score import HORIZON_SECONDS as OVERNIGHT_HORIZON, Scorebook
from .profit_goal import TargetScore
from .runtime import running_terminal
from .strategy import PythonStrategy

TRADE_LIMIT = 8
HORIZON_SECONDS = 15 * 60


class Trial:
    def __init__(self, market, engine, *, deadline=None, calibration=None, clock_ms=now_ms):
        self.market = market
        self.engine = engine
        self.deadline = deadline
        self.calibration = calibration
        self.clock_ms = clock_ms
        self.trade_limit = engine.trade_limit
        self.history_limit = self.trade_limit or 1000
        self.rejections = Counter()
        self.last_rejection = None

    def step(self):
        trades = self.engine.list_trades(limit=self.history_limit)
        is_open = any(trade["status"] == "OPEN" for trade in trades)
        deadline_reached = self.deadline is not None and self.clock_ms() >= int(self.deadline.timestamp() * 1000)
        if deadline_reached and is_open:
            self.engine.tick()
            return "FINALIZING"
        if deadline_reached or (not is_open and len(trades) == self.trade_limit):
            status = self.engine.status()["session"]
            if status and status["status"] in {"RUNNING", "PAUSED"}:
                try:
                    self.engine.stop_session(status["id"])
                except ValueError:
                    if self.engine.session(status["id"])["status"] != "STOPPED":
                        raise
            return "COMPLETE"
        if is_open:
            return "TRACKING"
        if self.engine.entry_until_ms is not None and self.clock_ms() >= self.engine.entry_until_ms:
            return "WAITING_FOR_END"
        health = self.market.health()
        if health["source"] != "bybit" or not health["fresh"] or health["status"] != "live":
            return "WAITING_FOR_BYBIT"
        if not all(self.engine.instrument_lot(symbol) is not None for symbol in SYMBOLS):
            return "WAITING_FOR_INSTRUMENTS"
        status = self.engine.status()["session"]
        if status is None or status["status"] not in {"RUNNING", "PAUSED"}:
            self.engine.start_session()
            return "SCANNING"
        if status["status"] == "PAUSED":
            return "PAUSED"
        active = [row for row in self.engine.list_signals(status["id"], limit=20) if row["status"] == "ACTIVE"]
        active.sort(key=lambda row: (
            -row.get("entry_grade", {}).get("estimated_net_usdt", 0),
            -len(row.get("knowledge_context", {}).get("verified_factors", ())), row["created_at"], row["symbol"],
        ))
        for row in active:
            try:
                self.engine.confirm_entry(row["id"])
            except ValueError as exc:
                rejection = (row["id"], str(exc))
                if rejection != self.last_rejection:
                    self.rejections[str(exc)] += 1
                    self.last_rejection = rejection
            else:
                return "TRACKING"
        return "SCANNING"

    def report(self, state, started):
        trades = list(reversed(self.engine.list_trades(limit=self.history_limit)))
        closed = [trade for trade in trades if trade["status"] == "CLOSED"]
        scored = [trade["pnl_net"] for trade in closed if trade["pnl_net"] is not None]
        report = {
            "state": state, "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "started_at": started, "source": "Bybit V5 public linear", "execution": "paper",
            "initial_balance_usdt": 50, "leverage": self.engine.leverage,
            "max_trade_seconds": self.engine.trade_horizon_seconds,
            "exit_policy": ("Структурный стоп, цель от 3× чистого расчётного риска, закрытие у лимита времени"
                            if self.deadline else
                            "Структурный стоп, закрытие от 2,5× издержек или откат на треть от пика чистой прибыли"),
            "limit": self.trade_limit, "opened": len(trades), "closed": len(closed), "scored": len(scored),
            "incomplete": len(closed) - len(scored), "wins": sum(value > 0 for value in scored),
            "net_usdt": round(sum(scored), 8), "capital": self.engine.capital_view(), "market": self.market.health(),
            "latest_signals": self.engine.list_signals(limit=4), "confirm_rejections": dict(self.rejections),
            "knowledge": self.engine.experience_report(), "trades": trades,
        }
        if self.engine.protection_profiles:
            report["protection_profiles"] = self.engine.protection_profiles
            report["exit_policy"] = "Структурный стоп, цель 3 к 1 и экспериментальная защита по сценарию"
        if self.engine.risk.min_target_usdt or self.engine.risk.min_target_cost_multiple:
            report["entry_target"] = {
                "minimum_net_usdt": float(self.engine.risk.min_target_usdt),
                "minimum_net_to_cost_multiple": float(self.engine.risk.min_target_cost_multiple),
                "min_net_reward_risk": float(self.engine.risk.min_net_reward_risk),
            }
        if self.deadline:
            report.update(scheduled_end=self.deadline.isoformat(),
                          entry_until=datetime.fromtimestamp(self.engine.entry_until_ms / 1000,
                                                            self.deadline.tzinfo).isoformat(),
                          scorebook=self.calibration, graded_setups=self.engine.grade_summary())
        return report


def write_report(path, report):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description="Онлайн-проверка виртуальных сделок Bybit.")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--until", type=datetime.fromisoformat, help="Конец прогона с часовым поясом.")
    parser.add_argument("--scorebook", type=Path)
    parser.add_argument("--minimum-net-profit", type=float, default=0)
    parser.add_argument("--profit-to-costs", type=float, default=0)
    parser.add_argument("--reachability-only", action="store_true",
                        help="Виртуальное сравнение по частоте достижения цели.")
    parser.add_argument("--adaptive-protection", action="store_true",
                        help="Использовать экспериментальную защиту по сценарию.")
    args = parser.parse_args()
    if bool(args.until) != bool(args.scorebook) or (args.until is not None and args.until.utcoffset() is None):
        parser.error("Для прогона по времени укажите --until с часовым поясом и --scorebook.")
    calibration = json.loads(args.scorebook.read_text(encoding="utf-8")) if args.scorebook else None
    profit_target_mode = bool(args.minimum_net_profit or args.profit_to_costs)
    target_book = bool(calibration and "target_groups" in calibration)
    if profit_target_mode != target_book or (args.reachability_only and not target_book):
        parser.error("Целевой режим требует отдельной калибровки расстояния до цели.")
    risk = (RiskSettings(min_target_usdt=args.minimum_net_profit,
                         min_target_cost_multiple=args.profit_to_costs) if profit_target_mode else None)
    if calibration:
        grader = (TargetScore(calibration, risk, reachability_only=args.reachability_only)
                  if target_book else Scorebook(calibration))
        summary = {key: value for key, value in calibration.items() if key not in {"groups", "target_groups"}}
        if target_book:
            summary["entry_filter"] = "target_reach" if args.reachability_only else "positive_mean"
        limit = None
        horizon = OVERNIGHT_HORIZON
        entry_until = int(args.until.timestamp() * 1000) - horizon * 1000
    else:
        grader = summary = entry_until = None
        limit = TRADE_LIMIT
        horizon = HORIZON_SECONDS
    directory = args.directory
    path = directory / "report.json"
    stopped = Event()
    for signum in (SIGINT, SIGTERM):
        signal(signum, lambda *_: stopped.set())

    from PySide6.QtCore import QCoreApplication
    from .desktop_socket import DesktopSocket
    qt = QCoreApplication([])
    started = datetime.now().astimezone().isoformat(timespec="seconds")
    with running_terminal(directory, mode="bybit", provider=PythonStrategy(), socket_factory=DesktopSocket,
                          record_quotes=bool(args.until), risk=risk,
                          trade_horizon_seconds=horizon, trade_limit=limit, avoid_funding=True,
                          trail_profit_third=not args.until and not args.adaptive_protection,
                          entry_until_ms=entry_until, strict_trade_deadline=bool(args.until), signal_grader=grader,
                          use_adaptive_protection=args.adaptive_protection) as (market, engine):
        if path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            started = previous.get("started_at", started)
        trial = Trial(market, engine, deadline=args.until, calibration=summary)
        last_report = None
        next_report = 0
        while not stopped.is_set():
            qt.processEvents()
            state = trial.step()
            if state != last_report or monotonic() >= next_report:
                report = trial.report(state, started)
                write_report(path, report)
                if last_report != state:
                    limit_label = f"/{limit}" if limit is not None else ""
                    print(f"{report['updated_at']} {state} — входов {report['opened']}{limit_label}, "
                          f"закрыто {report['closed']}{limit_label}", flush=True)
                next_report = monotonic() + 5
                last_report = state
            if state == "COMPLETE":
                if shutil.which("notify-send"):
                    run(["notify-send", "Торговый ассистент",
                         f"Онлайн-проверка завершена. Виртуальных сделок закрыто: {report['closed']}."],
                        timeout=5, check=False)
                return
            stopped.wait(0.25)
        write_report(path, trial.report("INTERRUPTED", started))


if __name__ == "__main__":
    main()
