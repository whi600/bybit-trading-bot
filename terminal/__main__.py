"""Run the local terminal with Python, or make a consistent journal backup."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from .engine import RiskSettings
from .runtime import DEFAULT_DATA, PROJECT, RuntimeInUse, running_terminal
from .webapp import TerminalApplication, TerminalServer

def _backup(source: Path, directory: Path) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    filename = directory / f"{source.stem}-{stamp}.sqlite3"
    with NamedTemporaryFile(dir=directory, prefix=".backup-", delete=False) as temp:
        temporary = Path(temp.name)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(temporary)) as copy:
                original.backup(copy)
                if copy.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise sqlite3.DatabaseError("Резервная копия не прошла проверку целостности.")
        temporary.replace(filename)
    finally:
        temporary.unlink(missing_ok=True)
    return filename


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальный исследовательский терминал BTC и ETH.")
    parser.add_argument("--mode", choices=("replay", "bybit"), default="replay",
                        help="replay: синтетический рынок, bybit: публичный поток биржи")
    parser.add_argument("--port", type=int, default=8765, help="порт на 127.0.0.1")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA, help="каталог локальных данных")
    parser.add_argument("--record-quotes", action=argparse.BooleanOptionalAction, default=True,
                        help="в режиме Bybit сохранять пятисекундные агрегаты котировок")
    parser.add_argument("--risk-config", type=Path, help="JSON с допущениями виртуального исполнения")
    parser.add_argument("--backup", type=Path, metavar="DIRECTORY", help="сохранить копии баз и завершиться")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Порт должен быть от 1 до 65535.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    database = args.data_dir / f"{args.mode}-journal.sqlite3"
    market_database = args.data_dir / "bybit-market.sqlite3" if args.mode == "bybit" else None
    if args.backup:
        try:
            print(_backup(database, args.backup))
            if market_database and market_database.is_file():
                print(_backup(market_database, args.backup))
        except (OSError, sqlite3.Error) as exc:
            parser.exit(1, f"Не удалось сделать копию журнала: {exc}\n")
        return
    try:
        risk = _read_risk_settings(args.risk_config) if args.risk_config else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if not (PROJECT / "dist" / "index.html").is_file():
        parser.exit(1, "В dist нет собранного интерфейса.\n")

    try:
        _serve(args, risk)
    except KeyboardInterrupt:
        print("\nТерминал остановлен.")
    except PermissionError as exc:
        parser.exit(1, f"Локальный сервер не запустился: {exc}. Проверь запуск из обычного терминала.\n")
    except (OSError, sqlite3.Error, ValueError, RuntimeInUse) as exc:
        parser.exit(1, f"Ошибка запуска: {exc}\n")


def _read_risk_settings(config: Path) -> RiskSettings:
    values = json.loads(config.read_text(encoding="utf-8"))
    if not isinstance(values, dict):
        raise ValueError("Настройки виртуального исполнения должны быть JSON-объектом.")
    try:
        return RiskSettings(**values)
    except TypeError as exc:
        raise ValueError(f"Неверный параметр виртуального исполнения: {exc}") from exc


def _serve(args, risk: RiskSettings | None) -> None:
    with TerminalServer(args.port) as server:
        with running_terminal(args.data_dir, mode=args.mode, risk=risk,
                              record_quotes=args.record_quotes) as (market, engine):
            server.app = TerminalApplication(market, engine, PROJECT / "dist", args.mode)
            print(f"Терминал открыт на http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
