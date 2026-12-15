"""Closed-candle context for the level-hold tape signal."""

from .price_action import MINUTE, closed_window, direction, swings

WINDOWS = {"5": 36, "15": 32}


def assess_chart(windows, at, side, entry, stop, target):
    trend = None
    obstacles = []
    checked = []
    for interval, length in WINDOWS.items():
        step = int(interval) * MINUTE
        boundary = at // step * step
        closed = [bar for bar in windows.get(interval, ())
                  if bar.get("confirmed") and boundary - length * step <= bar["time"] < boundary]
        if not closed_window(closed, at, interval, length):
            continue
        checked.append(interval)
        highs, lows = swings(closed, interval, radius=2)
        if interval == "15":
            trend = direction(highs, lows)
        for pivot in highs if side > 0 else lows:
            if side * (pivot.value - entry) > 0:
                obstacles.append((side * (pivot.value - entry), pivot, interval))
    result = {"intervals": checked, "trend_15m": trend, "against_trend": trend == -side}
    if obstacles:
        distance, pivot, interval = min(obstacles, key=lambda item: item[0])
        result.update(level=pivot.value, level_interval=interval,
                      level_distance_pct=distance / entry * 100,
                      level_before_target=distance < side * (target - entry),
                      level_within_stop_distance=distance <= abs(entry - stop))
    return result
