"""Create separate SQLite snapshots for moving the bot to a server."""

from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import os
import sqlite3

STATE_FILES = ("bybit-journal.sqlite3", ".telegram.sqlite3")
MARKET_FILE = "bybit-market.sqlite3"


def backup(source, destination, *, include_market=False):
    names = (*STATE_FILES, MARKET_FILE) if include_market else STATE_FILES
    sources = [source / name for name in names]
    for path in sources:
        if not path.is_file():
            raise FileNotFoundError(path)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    for path in sources:
        target = destination / path.name
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(target)) as snapshot:
                original.backup(snapshot)
                if snapshot.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError(f"Проверка копии SQLite не прошла · {path.name}")
        print(path.name)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--include-market", action="store_true")
    args = parser.parse_args()
    backup(args.source, args.destination, include_market=args.include_market)
