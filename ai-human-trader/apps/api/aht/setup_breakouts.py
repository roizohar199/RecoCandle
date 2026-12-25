from collections.abc import Sequence
from dataclasses import dataclass
from math import floor, isfinite
from typing import Literal

from .contracts import Candle
from .vision import ChartInput

NQ_TICK_SIZE = 0.25
SHORT_BAR_SECONDS = 15
SHORT_CONFIRMATION_SECONDS = 45
SHORT_LOOKBACK_BARS = 3
SHORT_CONTEXT_BARS = SHORT_LOOKBACK_BARS + SHORT_CONFIRMATION_SECONDS // SHORT_BAR_SECONDS + 2


@dataclass(frozen=True)
class ShortBreakout:
    level: float
    bar_closed_at: int


def short_reversal_confirmed(
    candles: Sequence[Candle], snapshot_epoch: float, tick_size: float, coverage_started_at: float | None,
) -> bool:
    """The last closed 15s bar at the model snapshot must close one tick below the prior low."""
    if (not isfinite(snapshot_epoch) or not isfinite(tick_size) or tick_size <= 0
            or coverage_started_at is None or not isfinite(coverage_started_at)):
        return False
    boundary = floor(snapshot_epoch / SHORT_BAR_SECONDS) * SHORT_BAR_SECONDS
    previous_open = boundary - 2 * SHORT_BAR_SECONDS
    if coverage_started_at > previous_open:
        return False
    pair = [bar for bar in candles if previous_open <= bar.time < boundary]
    if len(pair) != 2 or pair[0].time != previous_open or pair[1].time != previous_open + SHORT_BAR_SECONDS:
        return False
    for bar in pair:
        if not all(isfinite(value) for value in (bar.open, bar.high, bar.low, bar.close)):
            return False
        if not (0 < bar.low <= min(bar.open, bar.close) and max(bar.open, bar.close) <= bar.high):
            return False
    return pair[1].close <= pair[0].low - tick_size


def short_breakout_confirmations(
    candles: Sequence[Candle], quote_time: float, price: float, tick_size: float,
) -> dict[Literal["BUY", "SELL"], ShortBreakout]:
    """Use the latest closed breakout in each direction and require price to hold beyond its level."""
    events: dict[Literal["BUY", "SELL"], ShortBreakout] = {}
    for index in range(SHORT_LOOKBACK_BARS, len(candles)):
        candle = candles[index]
        closed_at = candle.time + SHORT_BAR_SECONDS
        if not 0 <= quote_time - closed_at <= SHORT_CONFIRMATION_SECONDS:
            continue
        previous = candles[index - SHORT_LOOKBACK_BARS:index]
        if any(candle.time - bar.time != SHORT_BAR_SECONDS * (SHORT_LOOKBACK_BARS - offset)
               for offset, bar in enumerate(previous)):
            continue
        high = max(bar.high for bar in previous)
        low = min(bar.low for bar in previous)
        if candle.close >= high + tick_size:
            events["BUY"] = ShortBreakout(high, closed_at)
        elif candle.close <= low - tick_size:
            events["SELL"] = ShortBreakout(low, closed_at)
    return {side: event for side, event in events.items()
            if (price - event.level if side == "BUY" else event.level - price) >= tick_size}


def higher_timeframe_breakouts(charts: ChartInput) -> set[tuple[str, int, str]]:
    """Identify forming 5m and 15m candles beyond their recent completed range."""
    breakouts: set[tuple[str, int, str]] = set()
    for timeframe in ("5m", "15m"):
        candles = charts.frames.get(timeframe, [])
        if len(candles) < 3:
            continue

        current = candles[-1]
        completed = candles[-5:-1]
        high = max(candle["high"] for candle in completed)
        low = min(candle["low"] for candle in completed)
        if current["close"] >= high + NQ_TICK_SIZE:
            breakouts.add((timeframe, current["time"], "BUY"))
        elif current["close"] <= low - NQ_TICK_SIZE:
            breakouts.add((timeframe, current["time"], "SELL"))

    return breakouts
