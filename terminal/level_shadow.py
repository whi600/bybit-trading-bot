"""Collect hypothetical Level Hold entries from the public tape in a separate journal."""

import argparse
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import fcntl
import json
import logging
import os
import signal
import sqlite3
from threading import Event
from time import time_ns

from . import level_hold
from .capital import CapitalSettings, bankruptcy_price, decimal, liquidation_level

DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "level-hold-shadow.sqlite3"
HOLD_MS = level_hold.LevelHoldStrategy.holding_seconds * 1000
STRESS_SLIPPAGE = Decimal("0.0003")
WIDE_SPREAD = Decimal("0.0015")
OPEN_GAP_MAX_MS = 3_000
COOLDOWN_MS = 300_000
RETENTION_MS = 30 * level_hold.DAY_MS
SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, direction INTEGER NOT NULL, family TEXT NOT NULL,
    signal_at INTEGER NOT NULL, resolved_at INTEGER, closed_at INTEGER, reason TEXT,
    state TEXT NOT NULL, pnl_net REAL, stress_net REAL, details TEXT NOT NULL,
    UNIQUE(symbol, signal_at)
);
CREATE INDEX IF NOT EXISTS shadow_open ON cases(state) WHERE resolved_at IS NULL;
CREATE INDEX IF NOT EXISTS shadow_recent ON cases(symbol, direction, signal_at DESC);
"""


def latest_complete_second(at):
    return at // 1000 * 1000 - 1


class ShadowJournal:
    def __init__(self, database, market):
        self.db = database
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.market = market
        self.tape = market.level_tape
        self.capital = CapitalSettings()
        self.bucket = self.second = self.day = None

    def _plan(self, symbol, idea, quote, now):
        if quote.get("fresh") is not True:
            raise ValueError("NO_FRESH_BOOK")
        if (quote.get("next_funding_at_ms") or 0) <= now + 120_000:
            raise ValueError("FUNDING")
        lot = self.market.instrument_lot(symbol)
        if lot is None:
            raise ValueError("NO_CONTRACT_PARAMETERS")
        entry, stop, target, tick, size, _, risk = level_hold.levels(
            idea, quote, lot, self.capital.balance, self.capital.leverage,
        )
        liq = liquidation_level(entry, size, self.capital.leverage, idea["direction"], lot)
        plan = dict(entry=entry, stop=stop, target=target, tick=tick, size=size, risk=risk,
                    initial_margin_balance=self.capital.balance, liquidation=liq)
        return {key: str(value) if value is not None else None for key, value in plan.items()}

    def _scan(self, now):
        at = now // 10_000 * 10_000 - 1
        if at == self.bucket:
            return
        self.bucket = at
        day_end = (now // level_hold.DAY_MS + 1) * level_hold.DAY_MS
        if now + HOLD_MS + level_hold.SIGNAL_MS + 5_000 >= day_end:
            return
        for symbol in level_hold.SYMBOLS:
            history = self.tape.quotes(symbol, at - 299_000, at)
            if not history or history[0]["ts"] > at - 285_000 or history[-1]["ts"] != at:
                continue
            if not (idea := level_hold.detect_shadow(history, at)):
                continue
            direction = idea["direction"]
            if self.db.execute(
                "SELECT 1 FROM cases WHERE symbol=? AND direction=? "
                "AND (resolved_at IS NULL OR signal_at>?) LIMIT 1", (symbol, direction, at - COOLDOWN_MS),
            ).fetchone():
                continue
            details = {"idea": idea, "day_end": day_end, "leverage": self.capital.leverage}
            quote = self.tape.snapshot(symbol, now)
            try:
                details["initial_plan"] = self._plan(symbol, idea, quote, now)
            except ValueError as exc:
                self.db.execute(
                    "INSERT OR IGNORE INTO cases(symbol,direction,family,signal_at,resolved_at,reason,state,details) "
                    "VALUES (?,?,?,?,?,?,'SKIPPED',?)",
                    (symbol, direction, idea["family"], at, now, str(exc), json.dumps(details)),
                )
            else:
                details.update(cursor=at, ready_at=now + level_hold.DELAY_MS)
                self.db.execute(
                    "INSERT OR IGNORE INTO cases(symbol,direction,family,signal_at,state,details) "
                    "VALUES (?,?,?,?,'WAITING',?)", (symbol, direction, idea["family"], at, json.dumps(details)),
                )

    def _save(self, case, details, state):
        self.db.execute("UPDATE cases SET state=?, details=? WHERE id=?",
                        (state, json.dumps(details), case["id"]))

    def _resolve(self, case, details, now, reason, *, closed_at=None, ordinary=None, stress=None):
        state = "CLOSED" if ordinary is not None else "SKIPPED"
        self.db.execute(
            "UPDATE cases SET state=?, details=?, resolved_at=?, closed_at=?, reason=?, pnl_net=?, stress_net=? WHERE id=?",
            (state, json.dumps(details), now, closed_at, reason, ordinary, stress, case["id"]),
        )

    def _finish(self, case, details, now, quote, reason, *, closed_at):
        plan = details["plan"]
        entry, quantity = decimal(plan["entry"]), decimal(plan["size"])
        side = case["direction"]
        if reason == "TP":
            reference, fee, slippage = decimal(plan["target"]), level_hold.MAKER, Decimal(0)
        elif reason == "LIQUIDATION":
            reference = bankruptcy_price(entry, details["leverage"], side)
            fee, slippage = level_hold.TAKER, Decimal(0)
        else:
            key = ("bid_low" if side > 0 else "ask_high") if reason == "SL" else ("bid" if side > 0 else "ask")
            reference, fee, slippage = decimal(quote[key]), level_hold.TAKER, level_hold.SLIPPAGE
        stress_slippage = slippage
        if slippage:
            depth = decimal(quote["bid_size" if side > 0 else "ask_size"])
            surcharge = Decimal("0.0005") if depth < quantity else Decimal(0)
            slippage += surcharge
            stress_slippage = STRESS_SLIPPAGE + surcharge
        outputs = []
        for slip in (slippage, stress_slippage):
            fill = reference * (1 - side * slip)
            fees = quantity * (entry * level_hold.MAKER + fill * fee)
            outputs.append(float(side * (fill - entry) * quantity - fees))
        risk = float(plan["risk"])
        details.update(exit_quote_at=quote["ts"], net_r=outputs[0]/risk, stress_r=outputs[1]/risk)
        self._resolve(case, details, now, reason, closed_at=closed_at, ordinary=outputs[0], stress=outputs[1])

    def _advance(self, case, now):
        details = json.loads(case["details"])
        state, symbol, side = case["state"], case["symbol"], case["direction"]
        if state == "WAITING" and now < details["ready_at"]:
            return
        if state == "WAITING" and now >= case["signal_at"] + 1 + level_hold.SIGNAL_MS:
            self._resolve(case, details, now, "POST_DELAY_EXPIRED")
            return
        until = latest_complete_second(now)
        if state == "RESTING":
            until = min(until, latest_complete_second(details["expires_at"]))
        elif state == "OPEN":
            until = min(until, (details["deadline_at"] + 1) // 1000 * 1000 - 1)
        first = details["cursor"] + 1000
        samples = self.tape.quotes(symbol, first, until) if first <= until else []
        if state == "WAITING":
            stop = decimal(details["initial_plan"]["stop"])
            current = self.tape.snapshot(symbol, now)
            try:
                expected = range(first, until + 1, 1000)
                if len(samples) != len(expected) or any(row["ts"] != stamp for row, stamp in zip(samples, expected)):
                    raise ValueError("TAPE_GAP")
                plan = self._plan(symbol, details["idea"], current, now)
                if any(level_hold.stop_touched(row, stop, side) for row in [*samples, current]):
                    raise ValueError("STOP_BEFORE_POST")
            except ValueError as exc:
                self._resolve(case, details, now, str(exc))
                return
            details.update(plan=plan, posted_at=now, expires_at=now+level_hold.LIMIT_MS,
                           cursor=latest_complete_second(now)+1000)
            self._save(case, details, "RESTING")
            return
        plan = details["plan"]
        entry, tick = decimal(plan["entry"]), decimal(plan["tick"])
        for row in samples:
            missing = row["ts"] - details["cursor"] - 1000
            if missing and (state != "OPEN" or not 0 < missing <= OPEN_GAP_MAX_MS):
                self._resolve(case, details, now, "TAPE_GAP")
                return
            ts = details["cursor"] = row["ts"]
            if state == "RESTING":
                spread = (decimal(row["ask"])-decimal(row["bid"])) / decimal(row["price"])
                if spread > WIDE_SPREAD:
                    self._resolve(case, details, now, "LIMIT_SPREAD")
                    return
                if not level_hold.traded_through(row, entry, tick, side):
                    continue
                funding = row.get("next_funding_at_ms") or 0
                if funding <= ts + 60_000:
                    self._resolve(case, details, now, "FUNDING_AT_FILL")
                    return
                details.update(opened_at=ts, deadline_at=min(ts+HOLD_MS, funding-60_000, details["day_end"]))
                state = "OPEN"
            mark = row.get("mark_price")
            if mark is not None and plan["liquidation"] is not None and side*(decimal(mark)-decimal(plan["liquidation"])) <= 0:
                reason = "LIQUIDATION"
            elif ts >= details["deadline_at"]:
                reason = "TIME"
            elif level_hold.stop_touched(row, decimal(plan["stop"]), side):
                reason = "SL"
            elif ts > details["opened_at"] and level_hold.traded_through(row, decimal(plan["target"]), tick, -side):
                reason = "TP"
            else:
                if missing:
                    details["missing_while_open_seconds"] = details.get("missing_while_open_seconds", 0) + missing // 1000
                details["last_quote"] = row
                continue
            if missing:
                self._resolve(case, details, now, "TAPE_GAP_AT_EXIT")
                return
            self._finish(case, details, now, row, reason, closed_at=ts)
            return
        # A gap may conceal a fill or exit, so it cannot produce a learning label.
        if details["cursor"] < until:
            if state != "OPEN" or now >= details["deadline_at"] or until - details["cursor"] > OPEN_GAP_MAX_MS:
                self._resolve(case, details, now, "TAPE_GAP")
            elif samples:
                self._save(case, details, state)
        elif state == "RESTING" and now >= details["expires_at"]:
            self._resolve(case, details, now, "LIMIT_NOT_FILLED")
        elif state == "OPEN" and now >= details["deadline_at"]:
            last_quote = details["last_quote"]
            self._finish(case, details, now, last_quote, "TIME", closed_at=details["deadline_at"])
        elif samples:
            self._save(case, details, state)

    def tick(self, now):
        second = now // 1000
        if second == self.second:
            return
        with self.db:
            self.tape.advance(now)
            rows = self.db.execute("SELECT * FROM cases WHERE resolved_at IS NULL").fetchall()
            for case in rows:
                self._advance(case, now)
            self._scan(now)
            day = now // level_hold.DAY_MS
            if day != self.day:
                self.db.execute("DELETE FROM cases WHERE resolved_at<?", (now-RETENTION_MS,))
                self.day = day
        self.second = second


def stats(database):
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT family, state, reason, COUNT(*), SUM(pnl_net), SUM(stress_net) FROM cases "
            "GROUP BY family,state,reason ORDER BY family,state,reason",
        )
        stats_keys = ("family", "state", "reason", "count", "net_usdt", "stress_usdt")
        return [dict(zip(stats_keys, row, strict=True)) for row in rows]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--stats", action="store_true", help="read the journal and exit")
    args = parser.parse_args()
    if args.stats:
        print(json.dumps(stats(args.db), indent=2, ensure_ascii=False))
        return
    from .market import MarketFeed

    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    args.db.parent.mkdir(parents=True, exist_ok=True)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with args.db.with_suffix(args.db.suffix + ".lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "A collector already uses this journal.\n")
        with closing(sqlite3.connect(args.db)) as db:
            market = MarketFeed("bybit", on_demand_depth=True)
            market.set_level_tape(True)
            journal = ShadowJournal(db, market)
            market.start()
            logging.info("Level Hold shadow journal ready at %s", args.db)
            heartbeat = None
            try:
                while not stop.is_set():
                    now = time_ns() // 1_000_000
                    journal.tick(now)
                    minute = now // 60_000
                    if heartbeat != minute:
                        fresh = sum(market.level_tape.snapshot(symbol, now)["fresh"] for symbol in level_hold.SYMBOLS)
                        lots = sum(market.instrument_lot(symbol) is not None for symbol in level_hold.SYMBOLS)
                        count = db.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
                        logging.info("Books %d/%d; contract filters %d/%d; journal rows %d",
                                     fresh, len(level_hold.SYMBOLS), lots, len(level_hold.SYMBOLS), count)
                        heartbeat = minute
                    stop.wait(.2)
            finally:
                market.stop()


if __name__ == "__main__":
    main()
