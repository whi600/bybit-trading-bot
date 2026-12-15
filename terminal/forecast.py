"""Persist and grade predictions independently of simulated executions."""

from math import isclose


HORIZON_SECONDS = 1800
QUOTE_WINDOW_MS = 5_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS forecasts (
    signal_id TEXT PRIMARY KEY REFERENCES signals(id),
    source TEXT NOT NULL, symbol TEXT NOT NULL, model_version TEXT NOT NULL,
    prompt_version INTEGER, knowledge_version TEXT NOT NULL,
    probability_up REAL NOT NULL, probability_down REAL NOT NULL, expected_return_bps REAL NOT NULL,
    reference_mid TEXT NOT NULL, observed_at INTEGER NOT NULL, target_at INTEGER NOT NULL,
    outcome TEXT, outcome_at INTEGER, outcome_mid TEXT, brier REAL
);
CREATE INDEX IF NOT EXISTS pending_forecasts ON forecasts(target_at) WHERE outcome IS NULL;
CREATE INDEX IF NOT EXISTS forecast_history ON forecasts(
    source, symbol, model_version, prompt_version, knowledge_version, target_at DESC
) WHERE brier IS NOT NULL;
"""


def probabilities(up, down, move):
    numbers = up, down, move
    if any(type(value) not in (int, float) or not -10_000 <= value <= 10_000 for value in numbers):
        raise ValueError("Прогноз должен содержать три конечных числа")
    if not (0 <= up <= 1 and 0 <= down <= 1 and isclose(up + down, 1, abs_tol=1e-6, rel_tol=0)):
        raise ValueError("Вероятности должны лежать от 0 до 1 и в сумме давать 1")
    return {"probability_up": up, "probability_down": down, "expected_return_bps": move}


def grade(probability_up, reference_mid, outcome_mid):
    if outcome_mid == reference_mid:
        return "TIE", None
    up = outcome_mid > reference_mid
    return ("UP" if up else "DOWN"), (probability_up - int(up)) ** 2


def momentum_direction(snapshot):
    indicators = snapshot.get("indicators") or {}
    for minutes in (5, 15, 2):
        change = indicators.get(f"return_{minutes}m_pct")
        if type(change) in (int, float) and 0 < abs(change) <= 100:
            return "UP" if change > 0 else "DOWN"
    return None
