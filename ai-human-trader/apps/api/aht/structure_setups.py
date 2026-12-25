"""Confirmed SIR and breaker-block entries, shared by live trading and replay."""

from dataclasses import dataclass
from typing import Literal

from .contracts import Candle

Setup = Literal["sir", "breaker_block", "dalton_acceptance", "dalton_rejection"]
Side = Literal["BUY", "SELL"]
TRIGGER_SECONDS = 8


@dataclass(frozen=True)
class StructureEntry:
    setup: Setup
    side: Side
    formation: int
    confirmed_at: int
    low: float
    high: float
    invalidation: float

    @property
    def reason(self) -> str:
        if self.setup == "dalton_acceptance":
            return f"דלטון · קבלה מחוץ לאזור הערך הקודם ב־{self.low:.2f}, שני נרות 15 שניות ונפח בחוץ"
        if self.setup == "dalton_rejection":
            return f"דלטון · דחייה וחזרה לאזור הערך הקודם ב־{self.low:.2f}, שני נרות 15 שניות בפנים"
        label = ("שבירת סווינג מוגן וחזרה ל־70%–80% עם אישור 15 שניות"
                 if self.setup == "sir" else "אזור שנשבר בסגירה ונבדק מחדש עם דחייה בנר 15 שניות")
        return f"{label} · אזור {self.low:.2f}–{self.high:.2f}"

    def actionable(self, at: float, last: float, quote: float, tick: float) -> bool:
        if not 0 <= at - self.confirmed_at < TRIGGER_SECONDS:
            return False
        # Avoid chasing beyond two points or submitting through the invalidation.
        if not all(self.low - 8 * tick <= price <= self.high + 8 * tick for price in (last, quote)):
            return False
        if self.side == "BUY":
            return min(last, quote) > self.invalidation
        return max(last, quote) < self.invalidation


def _pivot(before: Candle, bar: Candle, after: Candle, top: bool) -> bool:
    if top:
        return bar.high > max(before.high, after.high)
    return bar.low < min(before.low, after.low)


def _sir(bars: list[Candle], trigger: Candle, width: int, tick: float,
         side: Side) -> StructureEntry | None:
    short = side == "SELL"
    trend = [i for i in range(1, len(bars) - 1)
             if _pivot(bars[i-1], bars[i], bars[i+1], short)]
    if len(trend) < 2:
        return None
    prior, swing = trend[-2:]
    if (short and bars[swing].high <= bars[prior].high
            or not short and bars[swing].low >= bars[prior].low):
        return None
    middle = [i for i in range(prior + 1, swing)
              if _pivot(bars[i-1], bars[i], bars[i+1], not short)]
    if not middle:
        return None
    protected = bars[middle[-1]]
    anchor = bars[swing].high if short else bars[swing].low
    for i in range(swing + 1, len(bars)):
        bar = bars[i]
        broken = bar.close <= protected.low - tick if short else bar.close >= protected.high + tick
        if not broken:
            continue
        leg = bars[i:]
        if (trigger.time < bar.time + width or
                any(b.high >= anchor if short else b.low <= anchor for b in leg)):
            return None
        end = min(b.low for b in leg) if short else max(b.high for b in leg)
        lower, upper = sorted((end + .70 * (anchor - end), end + .80 * (anchor - end)))
        if (not lower <= trigger.close <= upper
                or (trigger.close >= trigger.open or trigger.high >= anchor if short
                    else trigger.close <= trigger.open or trigger.low <= anchor)):
            return None
        return StructureEntry("sir", side, bar.time, trigger.time + 15, lower, upper, anchor)
    return None


def _breaker(bars: list[Candle], trigger: Candle, width: int, tick: float,
             side: Side) -> StructureEntry | None:
    short = side == "SELL"
    for i in range(len(bars) - 3, -1, -1):
        origin, impulse = bars[i:i+2]
        low, high = origin.low, origin.high
        minimum = max(4 * tick, abs(origin.close - origin.open))
        if short:
            established = origin.close < origin.open and impulse.close >= high + tick
            impulse_body = impulse.close - impulse.open
        else:
            established = origin.close > origin.open and impulse.close <= low - tick
            impulse_body = impulse.open - impulse.close
        if not established or impulse_body < minimum:
            continue
        for j in range(i + 2, len(bars)):
            flip = bars[j]
            broken = flip.close <= low - tick if short else flip.close >= high + tick
            if not broken:
                continue
            if trigger.time < flip.time + width or any(
                    b.close >= high if short else b.close <= low for b in bars[j+1:]):
                break
            if short:
                retest = low <= trigger.high < high and trigger.close <= low - tick
            else:
                retest = low < trigger.low <= high and trigger.close >= high + tick
            if retest:
                return StructureEntry("breaker_block", side, origin.time, trigger.time + 15,
                                      low, high, high if short else low)
            break
    return None


def candidates(context: list[Candle], trigger: Candle, width: int, tick: float) -> list[StructureEntry]:
    """Use at most 24 contiguous context candles fully closed before the 15s trigger opened."""
    bars = [bar for bar in context if bar.time + width <= trigger.time][-24:]
    if len(bars) < 6 or trigger.time >= bars[-1].time + 2 * width:
        return []
    for i in range(len(bars) - 1, 0, -1):
        if bars[i].time - bars[i-1].time != width:
            bars = bars[i:]
            break
    if len(bars) < 6:
        return []
    entries: list[StructureEntry] = []
    for side in ("BUY", "SELL"):
        for rules in (_sir, _breaker):
            if entry := rules(bars, trigger, width, tick, side):
                entries.append(entry)
    return entries
