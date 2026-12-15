"""Captured trade conditions and chronological checks of recurring factors."""

import json
from math import isfinite
from pathlib import Path
from statistics import mean

from .trade_review import VERSION as REVIEW_VERSION, review_trade

DIRECTORY = Path(__file__).resolve().parent.parent / "knowledge"
FACTORS = {
    "volume_above_1_5": "объём свечи от 1,5 медианного",
    "aligned_prior_move": "предыдущее движение совпадает с направлением входа",
}
DEPENDENCE_WINDOW_MS = 15 * 60_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_experience (
    trade_id TEXT PRIMARY KEY REFERENCES trades(id),
    source TEXT NOT NULL, symbol TEXT NOT NULL, scenario TEXT, action TEXT NOT NULL,
    opened_at INTEGER NOT NULL, closed_at INTEGER NOT NULL, pnl_bps REAL, eligible INTEGER NOT NULL,
    context TEXT NOT NULL, outcome TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS experience_group ON trade_experience(source, scenario, action, opened_at);
CREATE TABLE IF NOT EXISTS experience_patterns (
    source TEXT NOT NULL, scenario TEXT NOT NULL, action TEXT NOT NULL, factor TEXT NOT NULL,
    verified INTEGER NOT NULL, checks TEXT NOT NULL, updated_at INTEGER NOT NULL,
    PRIMARY KEY (source, scenario, action, factor)
);
"""


class ScenarioBook:
    def __init__(self, directory=DIRECTORY, *, include_examples=True):
        document = json.loads((directory / "trader-scenarios.json").read_text(encoding="utf-8"))
        self.cards = document["cards"]
        self.version = document["version"]
        if not self.cards or any(not card["sources"] for card in self.cards.values()):
            raise ValueError("В каждой карточке сценария нужен источник")
        self.examples = ()
        if include_examples:
            with (directory / "bybit-scenario-examples.json").open(encoding="utf-8") as file:
                self.examples = json.load(file)["examples"]

    def context(self, setup, snapshot):
        card = self.cards[setup.kind]
        at = snapshot.get("snapshot_at_ms", 0)
        action = "LONG" if setup.direction > 0 else "SHORT"
        symbol = snapshot.get("symbol")
        matches = (
            row for row in self.examples
            if row["symbol"] == symbol and row["scenario"] == setup.kind and row["action"] == action
            and row["outcome_at_ms"] <= at and snapshot.get("source") == "bybit"
        )
        ordered = sorted(matches, key=lambda row: (
            abs(row["relative_volume"] - setup.relative_volume)
            + abs(row["prior_move_ranges"] - setup.prior_move_ranges), -row["signal_at_ms"],
        ))
        bid, ask = snapshot["bid"], snapshot["ask"]
        return {
            "scenario": setup.kind, "scenario_title": card["title"], "scenario_version": self.version,
            "sources": [source["url"] for source in card["sources"]],
            "example_ids": [row["id"] for row in ordered[:2]],
            "candle_at_ms": setup.candle_at, "boundary": setup.boundary,
            "signal_close": setup.close, "relative_volume": setup.relative_volume,
            "typical_range": setup.typical_range, "prior_move_ranges": setup.prior_move_ranges,
            "observed_at_ms": at, "spread_bps": (ask - bid) * 20_000 / (bid + ask),
            "factors": {"volume_above_1_5": setup.relative_volume >= 1.5,
                        "aligned_prior_move": setup.direction * setup.prior_move_ranges > 0.5},
        }


def study(rows, factor):
    """Use chronological groups, counting one observation in every 15-minute window."""
    observations = []
    next_at = 0
    for row in rows:
        present = json.loads(row["context"]).get("factors", {}).get(factor)
        if type(present) is not bool or row["opened_at"] < next_at:
            continue
        observations.append((present, row["pnl_bps"]))
        next_at = max(row["opened_at"] + DEPENDENCE_WINDOW_MS, row["closed_at"] + 1)
    split = len(observations) * 2 // 3
    checks = {}
    for label, segment, minimum in (
        ("training", observations[:split], 20), ("holdout", observations[split:], 10),
    ):
        group = [pnl for present, pnl in segment if present]
        controls = [pnl for present, pnl in segment if not present]
        avg = mean(group) if group else None
        base = mean(controls) if controls else None
        checks[label] = {"with_factor": len(group), "without_factor": len(controls), "mean_bps": avg,
                         "control_bps": base, "passed": len(group) >= minimum and len(controls) >= minimum
                         and avg > 0 and avg - base >= 2}
    return all(check["passed"] for check in checks.values()), checks


class Experience:
    def __init__(self, db):
        self.db = db
        db.executescript(SCHEMA)

    def verified(self, source, context, action):
        rows = self.db.execute(
            "SELECT factor FROM experience_patterns WHERE source=? AND scenario=? AND action=? AND verified=1 "
            "ORDER BY factor", (source, context["scenario"], action),
        )
        return [row["factor"] for row in rows if context["factors"].get(row["factor"])]

    def backfill_reviews(self):
        rows = self.db.execute(
            "SELECT id, details FROM trades WHERE status='CLOSED' AND "
            "COALESCE(json_extract(details,'$.post_trade_review.version'),0) < ?", (REVIEW_VERSION,),
        ).fetchall()
        for trade_id, details in rows:
            body = json.loads(details)
            review = review_trade(body)
            self.db.execute("UPDATE trades SET details=json_set(details,'$.post_trade_review',json(?)) WHERE id=?",
                            (json.dumps(review, ensure_ascii=False), trade_id))
        self.db.execute(
            "UPDATE trade_experience SET outcome=json_set(outcome,'$.post_trade_review',"
            "json((SELECT json_extract(details,'$.post_trade_review') FROM trades WHERE trades.id=trade_experience.trade_id))) "
            "WHERE COALESCE(json_extract(outcome,'$.post_trade_review.version'),0) < ?", (REVIEW_VERSION,),
        )
        return len(rows)

    def settle(self, trade, closed_at, outcome):
        context = trade.get("knowledge_context") or {}
        scenario = context.get("scenario")
        net = outcome.get("pnl_net")
        pnl_bps = 10_000 * net / trade["notional"] if net is not None and trade["notional"] > 0 else None
        eligible = (trade["source"] == "bybit" and scenario and not trade.get("coverage_gap")
                    and not outcome.get("coverage_gap") and not trade.get("manual_execution")
                    and pnl_bps is not None and isfinite(pnl_bps) and outcome.get("close_reason") != "MANUAL")
        result = self.db.execute(
            "INSERT OR IGNORE INTO trade_experience "
            "(trade_id,source,symbol,scenario,action,opened_at,closed_at,pnl_bps,eligible,context,outcome) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (trade["id"], trade["source"], trade["symbol"], scenario, trade["action"], trade["opened_at"],
             closed_at, pnl_bps, int(bool(eligible)), json.dumps(context, ensure_ascii=False),
             json.dumps(outcome, ensure_ascii=False)),
        )
        if not eligible or not result.rowcount:
            return
        key = (trade["source"], scenario, trade["action"])
        rows = self.db.execute(
            "SELECT opened_at, closed_at, pnl_bps, context FROM trade_experience WHERE source=? AND scenario=? AND action=? "
            "AND eligible=1 ORDER BY opened_at, trade_id", key,
        ).fetchall()
        for factor in FACTORS:
            verified, checks = study(rows, factor)
            self.db.execute(
                "INSERT INTO experience_patterns VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(source,scenario,action,factor) DO UPDATE SET "
                "verified=excluded.verified, checks=excluded.checks, updated_at=excluded.updated_at",
                (*key, factor, int(verified), json.dumps(checks), closed_at),
            )

    def report(self):
        summaries = self.db.execute(
            "SELECT source,scenario,action,COUNT(*) AS total, COUNT(pnl_bps) AS priced, SUM(eligible) AS eligible, "
            "SUM(CASE WHEN pnl_bps>0 THEN 1 ELSE 0 END) AS wins, AVG(pnl_bps) AS mean_bps "
            "FROM trade_experience GROUP BY source,scenario,action ORDER BY source,scenario,action",
        )
        patterns = [dict(row) for row in self.db.execute(
            "SELECT * FROM experience_patterns ORDER BY source,scenario,action,factor")]
        for row in patterns:
            row["checks"] = json.loads(row["checks"])
        reviews = [dict(row) for row in self.db.execute(
            "SELECT json_extract(outcome,'$.post_trade_review.result') AS result, "
            "json_extract(outcome,'$.post_trade_review.driver') AS driver, COUNT(*) AS total "
            "FROM trade_experience WHERE json_type(outcome,'$.post_trade_review')='object' "
            "GROUP BY result,driver ORDER BY total DESC,result,driver",
        )]
        return {"summaries": [dict(row) for row in summaries], "patterns": patterns, "review_summary": reviews}
