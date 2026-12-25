"""NQ absorption signals using the default RoiNQAbsorptionTriangles v11 rules."""

from collections import deque
from dataclasses import dataclass
from typing import Literal

from .contracts import Candle, Tick

MAX_CONFIRMATION_AGE = 12
TOLERANCE_TICKS = 1
MIN_DELTA = 3
RETEST_BARS = 5
CONFIRMATION_BARS = 3
PIVOT_STRENGTH = 2
PIVOT_WINDOW = 2 * PIVOT_STRENGTH + 1


@dataclass(frozen=True)
class AbsorptionSignal:
    side: Literal["BUY", "SELL"]
    level: float
    retest_at: int
    absorption_delta: int
    rejection_extreme: float
    confirmed_at: int
    confirmation_close: float

    def actionable(self, tick: Tick, now: float) -> bool:
        return (0 <= now - self.confirmed_at <= MAX_CONFIRMATION_AGE
                and (tick.last > self.rejection_extreme if self.side == "BUY"
                     else tick.last < self.rejection_extreme))


@dataclass
class _RowFlow:
    bid: int = 0
    ask: int = 0
    unclassified: bool = False

    def add(self, tick: Tick) -> None:
        if tick.bid is None or tick.ask is None or tick.bid >= tick.ask:
            self.unclassified = True
        elif tick.last >= tick.ask:
            self.ask += tick.volume
        elif tick.last <= tick.bid:
            self.bid += tick.volume
        else:
            self.unclassified = True


@dataclass
class _HalfMinute:
    rows: dict[int, _RowFlow]
    close: int


class RetestFlow:
    """Journal evidence for native ROI signals. Never generates or vetoes an entry."""

    def __init__(self, tick_size: float):
        self.tick_size = tick_size
        self.last_at: float | None = None
        self.complete_since = 0
        self.bars: dict[int, _HalfMinute] = {}

    def apply(self, tick: Tick) -> None:
        at = tick.timestamp.timestamp()
        start = int(at) // 30 * 30
        if self.last_at is None or at - self.last_at > 4:
            # A restart or a gap makes the current half-minute incomplete.
            self.bars.clear()
            self.complete_since = start + 30
        self.last_at = at
        if start not in self.bars:
            oldest = start - (CONFIRMATION_BARS + 1) * 60
            self.bars = {key: bar for key, bar in self.bars.items() if key >= oldest}
            self.bars[start] = _HalfMinute({}, 0)
        bar = self.bars[start]
        bar.close = round(tick.last / self.tick_size)
        bar.rows.setdefault(bar.close, _RowFlow()).add(tick)

    def evidence(self, event: AbsorptionSignal) -> dict:
        start = event.retest_at - 60
        if (self.last_at is None or self.last_at < event.retest_at or start < self.complete_since
                or start not in self.bars or start + 30 not in self.bars):
            return {"status": "unavailable"}
        direction = 1 if event.side == "BUY" else -1
        level = round(event.level / self.tick_size)
        halves = []
        for key in (start, start + 30):
            bar = self.bars[key]
            near = {price: row for price, row in bar.rows.items()
                    if abs(price - level) <= TOLERANCE_TICKS}
            if any(row.unclassified for row in near.values()):
                return {"status": "unavailable"}
            delta = max((direction * (row.bid - row.ask) for row in near.values()), default=0)
            distance = direction * (bar.close - level)
            halves.append({"bid_volume": sum(row.bid for row in near.values()),
                           "ask_volume": sum(row.ask for row in near.values()),
                           "peak_delta": delta, "close_distance_ticks": distance,
                           "held": delta >= MIN_DELTA and distance > 0})
        return {"status": "observed", "halves": halves}


@dataclass
class _Setup:
    level: int
    expires: int
    rejection: int | None = None
    retest_at: int = 0
    delta: int = 0


class AbsorptionTracker:
    def __init__(self, tick_size: float):
        self.tick_size = tick_size
        self.rows: dict[int, _RowFlow] = {}
        self.start: int | None = None
        # The first bucket following startup or a gap can be incomplete.
        self.complete = False
        self.previous_close: int | None = None
        self.latest: AbsorptionSignal | None = None
        self.levels: dict[int, dict[int, int]] = {-1: {}, 1: {}}
        self.setups: dict[int, _Setup] = {}
        self.minute_swings: deque[tuple[int, int]] = deque(maxlen=PIVOT_WINDOW)
        self.five_swings: deque[tuple[int, int]] = deque(maxlen=PIVOT_WINDOW)
        self.five_bucket: list[tuple[int, int]] = []

    def _reset_structure(self) -> None:
        self.previous_close = None
        self.latest = None
        self.levels[-1].clear()
        self.levels[1].clear()
        self.setups.clear()
        self.minute_swings.clear()
        self.five_swings.clear()
        self.five_bucket.clear()

    def apply(self, tick: Tick, current: Candle, previous: Candle | None) -> None:
        start = current.time
        if self.start != start:
            contiguous = self.start is not None and start == self.start + 60
            if not contiguous:
                self._reset_structure()
            elif self.complete and previous is not None and previous.time == self.start:
                self._close(previous)
            self.complete = contiguous
            self.start = start
            self.rows.clear()

        price = round(tick.last / self.tick_size)
        self.rows.setdefault(price, _RowFlow()).add(tick)

    def _close(self, candle: Candle) -> None:
        bar = candle.time // 60
        high, low, close = (round(price / self.tick_size) for price in (candle.high, candle.low, candle.close))
        candidates = []
        if self.previous_close is not None:
            for direction in (-1, 1):
                signal = self._evaluate(direction, bar, self.previous_close, close, high, low)
                if signal is not None:
                    candidates.append(signal)
        self.latest = candidates[0] if len(candidates) == 1 else None
        self.previous_close = close

        for direction, levels in self.levels.items():
            self.levels[direction] = {price: expiry for price, expiry in levels.items()
                                      if direction * (close - price) <= 0 and bar <= expiry}
        self._swings(self.minute_swings, high, low, close, bar + 90)
        self.five_bucket.append((high, low))
        if (bar + 1) % 5 == 0:
            if len(self.five_bucket) == 5:
                self._swings(self.five_swings, max(high for high, _ in self.five_bucket),
                             min(low for _, low in self.five_bucket), close, bar + 300)
            self.five_bucket.clear()

    def _swings(self, window: deque[tuple[int, int]], high: int, low: int, close: int, expiry: int) -> None:
        window.append((high, low))
        if len(window) != PIVOT_WINDOW:
            return
        peak, trough = window[PIVOT_STRENGTH]
        if peak >= close and all(h <= peak if i <= PIVOT_STRENGTH else h < peak
                                 for i, (h, _) in enumerate(window)):
            levels = self.levels[1]
            levels[peak] = max(levels.get(peak, 0), expiry)
        if trough <= close and all(low >= trough if i <= PIVOT_STRENGTH else low > trough
                                   for i, (_, low) in enumerate(window)):
            levels = self.levels[-1]
            levels[trough] = max(levels.get(trough, 0), expiry)

    def _evaluate(
        self, direction: int, bar: int, previous: int, close: int, high: int, low: int,
    ) -> AbsorptionSignal | None:
        setup = self.setups.get(direction)
        if setup is not None and (direction * (close - setup.level) < 0 or bar > setup.expires):
            del self.setups[direction]
            setup = None
        if setup is None:
            levels = (price for price, expiry in self.levels[direction].items()
                      if expiry >= bar and direction * (price - previous) >= 0)
            level = min(levels, key=lambda price: direction * price, default=None)
            if level is not None and direction * (close - level) > 0:
                self.setups[direction] = _Setup(level, bar + RETEST_BARS)
            return None
        if direction * (close - setup.level) <= 0:
            return None
        end = (bar + 1) * 60
        if setup.rejection is None:
            if low <= setup.level + TOLERANCE_TICKS and high >= setup.level - TOLERANCE_TICKS:
                deltas = ((row.bid - row.ask) * direction for price, row in self.rows.items()
                          if not row.unclassified and abs(price - setup.level) <= TOLERANCE_TICKS)
                delta = max(deltas, default=0)
                if delta >= MIN_DELTA:
                    setup.rejection = high if direction > 0 else low
                    setup.expires = bar + CONFIRMATION_BARS
                    setup.retest_at = end
                    setup.delta = delta
            return None
        if direction * (close - setup.rejection) <= 0:
            return None
        del self.setups[direction]
        side: Literal["BUY", "SELL"] = "BUY" if direction > 0 else "SELL"
        return AbsorptionSignal(side, setup.level * self.tick_size, setup.retest_at, setup.delta,
                                setup.rejection * self.tick_size, end, close * self.tick_size)
