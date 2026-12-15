"""Confirmed setup invalidation and trailing protection with an execution buffer."""

from dataclasses import dataclass
import json
from pathlib import Path

MINUTE_MS = 60_000
MAX_CLOSE_AGE_MS = 10_000
PROFILE_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "exit-protection.json"


@dataclass(frozen=True)
class Rules:
    reversal_minutes: int = 0
    trail_cost_multiple: float = 0


RULES = {
    "fixed": Rules(),
    "reversal_1m": Rules(reversal_minutes=1),
    "reversal_2m": Rules(reversal_minutes=2),
    "trail_standard": Rules(trail_cost_multiple=0.25),
    "trail_wide": Rules(trail_cost_multiple=0.50),
    "combined_quick": Rules(reversal_minutes=1, trail_cost_multiple=0.25),
    "combined_patient": Rules(reversal_minutes=2, trail_cost_multiple=0.50),
}


def load_profiles():
    document = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    return {scenario: profile for scenario, profile in document["profiles"].items() if profile in RULES}


def settings(profile, direction, boundary, typical_range, costs_bps, entry_price, risk_bps):
    # Compare net PnL and execution noise in basis points of the entry notional.
    rule = RULES[profile]
    range_bps = typical_range / entry_price * 10_000
    buffer = max(costs_bps * rule.trail_cost_multiple, range_bps * 0.20)
    return {
        "profile": profile, "direction": direction, "boundary": boundary,
        "reversal_minutes": rule.reversal_minutes, "reversal_buffer": typical_range * 0.025,
        "trail_enabled": bool(rule.trail_cost_multiple), "execution_buffer_bps": buffer,
        "minimum_locked_bps": max(buffer, risk_bps * 0.25 + buffer),
    }


def crossed(config, midpoint):
    return config["direction"] * (midpoint - config["boundary"]) < -config["reversal_buffer"]


def observe(config, state, ts, midpoint, net_bps):
    """Use only completed one-minute observations to tighten protection."""
    minute = ts // MINUTE_MS
    first_at = state.setdefault("first_at", ts)
    previous = state.get("last")
    new_minute = previous is not None and previous[0] // MINUTE_MS != minute
    if new_minute:
        previous_minute = previous[0] // MINUTE_MS
        complete = (previous_minute + 1 == minute
                    and minute * MINUTE_MS - previous[0] <= MAX_CLOSE_AGE_MS
                    and ts - minute * MINUTE_MS <= MAX_CLOSE_AGE_MS
                    and previous[0] - first_at >= 45_000)
        confirmed = complete and crossed(config, previous[1])
        state["reversal_streak"] = state.get("reversal_streak", 0) + 1 if confirmed else 0
        if complete and config["trail_enabled"]:
            peak = max(state.get("peak_closed_bps", 0), previous[2])
            state["peak_closed_bps"] = peak
            floor = peak * (2 / 3)
            if floor >= config["minimum_locked_bps"]:
                state["floor_bps"] = floor
    state["last"] = [ts, midpoint, net_bps]
    floor = state.get("floor_bps")
    if floor is not None and net_bps <= floor:
        return "BUFFERED_TRAIL"
    votes = config["reversal_minutes"]
    if new_minute and votes and state.get("reversal_streak", 0) >= votes and net_bps < 0 and crossed(config, midpoint):
        return "SETUP_FAILED"
    return None
