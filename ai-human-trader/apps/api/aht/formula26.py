"""Causal NQ resistance projections. This module never places or authorizes an order."""

import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import islice
from math import isfinite
from statistics import median
from typing import Any, Literal

from .formula26_ticks import DYNAMIC_DISTANCE, TickWindow, proof_valid
from .history import CandleHistory
from .market import Market
from .setup_breakouts import NQ_TICK_SIZE as TICK
from .vision import ChartInput

Bar = dict[str, Any]
Mode = Literal["classic", "dynamic_ticks"]
PERIOD = 900
LOOKBACK = 8
LIFETIME = 20 * PERIOD
ZONE = 0.50
MAX_DISTANCE = 4.0
MAX_AGE = 8
INSTRUCTION = (
    " quote.formula26 is optional NQ resistance from a closed 15m bearish candle or downswing: "
    "high + (high-low)/2.6 rounded to a tick. Two closed 15s bars show a touch and rejection. "
    "Set formula26=true only if this specific resistance supports your SELL with setup reversal. "
    "Cite the level and rejection in the reason. For WAIT or any independent setup set formula26=false. "
    "Keep evaluating independent setups normally. The projection alone cannot justify an entry."
)
DYNAMIC_INSTRUCTION = (
    " quote.formula26.turn is a single-touch tick reversal. The two 15s bars touched within 0.5 NQ points. "
    "After a rise and at least 250ms off the high, Last and Bid fell at least two ticks from the peak "
    "and versus one second ago. Both must remain 0.25 to 10 points below resistance. "
    "Check the short against the wider chart. A fading decline or late entry does not warrant approval."
)


@dataclass(frozen=True)
class Level:
    kind: Literal["candle", "swing"]
    high: float
    low: float
    level: float
    impulse_at: int
    ready_at: int


def _valid(bar: Bar) -> bool:
    return (all(isfinite(bar[k]) for k in ("open", "high", "low", "close"))
            and 0 < bar["low"] <= min(bar["open"], bar["close"])
            and max(bar["open"], bar["close"]) <= bar["high"])


def aggregate(minutes: Sequence[Bar], at: float) -> list[Bar]:
    """Use complete, aligned minutes only. Never bridge a gap, duplicate or partial bucket."""
    grouped: dict[int, list[Bar]] = {}
    for bar in minutes:
        start = int(bar["time"]) // PERIOD * PERIOD
        if start + PERIOD <= at:
            grouped.setdefault(start, []).append(bar)
    result = []
    for start, group in sorted(grouped.items()):
        if len(group) != 15 or any(b["time"] != start + 60*i or not _valid(b) for i, b in enumerate(group)):
            continue
        result.append(dict(time=start, open=group[0]["open"], high=max(b["high"] for b in group),
                           low=min(b["low"] for b in group), close=group[-1]["close"]))
    return result


def closed_window(bars: Sequence[Bar], at: float) -> list[Bar]:
    boundary = int(at) // PERIOD * PERIOD
    complete = [b for b in bars if b["time"] + PERIOD <= boundary]
    count = 0
    for b in reversed(complete):
        if b["time"] != boundary - PERIOD*(count+1) or not _valid(b):
            break
        count += 1
        if count == LOOKBACK + LIFETIME // PERIOD:
            break
    return complete[-count:] if count else []


def projections(bars: Sequence[Bar], at: float) -> list[Level]:
    """The numeric impulse, swing confirmation and expiry rules are NQ implementation choices."""
    window = closed_window(bars, at)
    active: list[Level] = []

    def add(kind: Literal["candle", "swing"], high: float, low: float, ready: int) -> None:
        price = round((high + (high-low)/2.6) / TICK) * TICK
        if any(b["time"] >= ready and b["close"] > price + ZONE for b in window):
            return
        if not any(other.level == price for other in active):
            active.append(Level(kind, high, low, price, impulse, ready))

    for i in range(len(window)-1, LOOKBACK-1, -1):
        bar = window[i]
        impulse = int(bar["time"])
        prior = window[i-LOOKBACK:i]
        size = bar["high"] - bar["low"]
        if (size < max(8.0, 1.5 * median(b["high"] - b["low"] for b in prior))
                or bar["open"] - bar["close"] < 0.60 * size):
            continue
        add("candle", bar["high"], bar["low"], impulse + PERIOD)
        # Freeze the broader range on the first subsequent closed higher low.
        # The trough is never retrospectively available at the impulse time.
        peak = max(bar["high"], *(b["high"] for b in prior))
        trough = bar["low"]
        for later in window[i+1:]:
            if later["low"] > trough:
                add("swing", peak, trough, int(later["time"]) + PERIOD)
                break
            trough = later["low"]
    return active


def levels(minutes: Sequence[Bar], at: float) -> list[Level]:
    return projections(aggregate(minutes, at), at)


def current(facts: Bar, at: float, last: float, bid: float | None) -> bool:
    return (0 <= at - facts["confirmed_at"] <= MAX_AGE and bid is not None
            and all(TICK <= facts["level"] - price <= MAX_DISTANCE for price in (last, bid)))


def rejection(item: Level, pair: Sequence[Bar], end: int) -> bool:
    """The two completed 15s bars must touch the zone and break the previous low."""
    return (item.ready_at <= end-30 and end < item.impulse_at + PERIOD + LIFETIME
            and [b["time"] for b in pair] == [end-30, end-15] and all(map(_valid, pair))
            and pair[1]["close"] <= pair[0]["low"] - TICK and pair[1]["close"] <= item.level - TICK
            and item.level - ZONE <= max(b["high"] for b in pair) <= item.level + ZONE)


def candidate(items: Sequence[Level], bars_15s: Sequence[Bar], at: float,
              last: float, bid: float | None) -> Bar | None:
    end = int(at) // 15 * 15
    pair = [b for b in bars_15s if end-30 <= b["time"] < end]
    for item in sorted(items, key=lambda v: abs(v.level - last)):
        if not rejection(item, pair, end):
            continue
        facts = {**asdict(item), "confirmed_at": end}
        if current(facts, at, last, bid):
            return facts
    return None


def matches(facts: Bar, frames: dict[str, list[Bar]], at: float, last: float, bid: float | None) -> bool:
    """Cross-check the minute-derived level against the actual frozen model chart and replay."""
    if "turn" in facts:
        end = int(at) // 15 * 15
        pair = [b for b in frames.get("15s", []) if end-30 <= b["time"] < end]
        proof = facts["turn"]
        if not isinstance(proof, dict) or len(pair) != 2 or proof.get("initial_high") != max(b["high"] for b in pair):
            return False
        # The full trade stream stays local. Replay can validate the captured
        # measurements and OHLC, but cannot reconstruct unrecorded prints.
        return any(rejection(item, pair, end)
                   and facts == {**asdict(item), "confirmed_at": end, "turn": proof}
                   and proof_valid(proof, item.level, end, at, last, bid)
                   for item in projections(frames.get("15m", []), at))
    return any(candidate([item], frames.get("15s", []), at, last, bid) == facts
               for item in projections(frames.get("15m", []), at))


class Scanner:
    """Feed-local cache. The only consumer is the normal serialized model loop."""

    def __init__(self, enabled: bool, mode: Mode = "classic"):
        self.enabled = enabled
        self.mode = mode
        self.tape = TickWindow() if enabled and mode == "dynamic_ticks" else None
        self.seen: set[tuple[str, int]] = set()
        self.reviewed_levels: dict[float, int] = {}
        self.reviewed_at = 0
        self.reset()

    def reset(self) -> None:
        # Do not reconsider an already reviewed level when the user re-arms.
        if self.tape is not None:
            self.tape.reset()
        self.bucket: int | None = None
        self.woken: int | None = None
        self.items: list[Level] = []
        self.status = "warming"
        self.last_review: Bar | None = None

    def invalidate(self) -> None:
        self.bucket = None

    def wake(self, at: float, last: float, bid: float | None, market: Market | None = None) -> bool:
        end = int(at) // 15 * 15
        if self.woken == end or end <= self.reviewed_at or at - end > MAX_AGE or bid is None:
            return False
        if self.tape is not None:
            # A touch alone must not consume this bar's only early model slot.
            if market is None or not any(TICK <= item.level - last <= DYNAMIC_DISTANCE for item in self.items):
                return False
            bars = [bar.model_dump() for bar in reversed(list(islice(reversed(market.bars["15s"]), 3)))]
            if self._turn(bars, at, last, bid) is None:
                return False
            self.woken = end
            return True
        if any(TICK <= item.level - last <= MAX_DISTANCE and TICK <= item.level - bid <= MAX_DISTANCE
               for item in self.items):
            self.woken = end
            return True
        return False

    def _turn(self, bars: Sequence[Bar], at: float, last: float, bid: float | None) -> Bar | None:
        if self.tape is None or bid is None:
            return None
        end = int(at) // 15 * 15
        pair = [b for b in bars if end-30 <= b["time"] < end]
        for item in sorted(self.items, key=lambda v: abs(v.level - last)):
            if (not all(TICK <= item.level - price <= DYNAMIC_DISTANCE for price in (last, bid))
                    or not rejection(item, pair, end)):
                continue
            proof = self.tape.trigger(item.level, end, at, last, bid)
            if proof is not None:
                return {**asdict(item), "confirmed_at": end, "turn": proof}
        return None

    def valid(self, facts: Bar, at: float, last: float, bid: float | None) -> bool:
        if not self.enabled:
            return False
        if self.tape is None:
            return "turn" not in facts and current(facts, at, last, bid)
        proof = facts.get("turn")
        return (isinstance(proof, dict) and 0 <= at - facts["confirmed_at"] <= MAX_AGE
                and self.tape.valid(proof, facts["level"], facts["confirmed_at"], at, last, bid))

    def _unused(self, item: Level) -> bool:
        return ((item.kind, item.impulse_at) not in self.seen
                and not any(abs(item.level - level) <= ZONE for level in self.reviewed_levels))

    def inspect(self, history: CandleHistory, market: Market, chart: ChartInput,
                at: float, last: float, bid: float | None) -> Bar | None:
        try:
            bucket = int(at) // PERIOD
            if bucket != self.bucket:
                minute_chart = history.chart(market, ("1m",), 480)
                minutes = [b for b in minute_chart.frames["1m"]
                           if b["time"] >= (minute_chart.coverage_started_at or 0)]
                bars = aggregate(minutes, at)
                self.seen = {key for key in self.seen if key[1] + PERIOD + LIFETIME > at}
                self.reviewed_levels = {v: expiry for v, expiry in self.reviewed_levels.items() if expiry > at}
                self.items = [v for v in projections(bars, at) if self._unused(v)]
                self.status = "watching" if len(closed_window(bars, at)) >= LOOKBACK + 1 else "warming"
                self.bucket = bucket
            if self.status == "candidate":
                self.status = "watching"
            end = int(at) // 15 * 15
            if (not self.items or end <= self.reviewed_at or market.coverage_started_at is None
                    or market.coverage_started_at.timestamp() > end-30):
                return None
            bars15 = chart.frames.get("15s", [])
            facts = (self._turn(bars15, at, last, bid) if self.tape is not None else
                     candidate(self.items, bars15, at, last, bid))
            if facts and matches(facts, chart.frames, at, last, bid):
                self.status = "candidate"
                return facts
        except Exception:
            # A malformed auxiliary series cannot interrupt normal chart review or the feed.
            if self.status != "error":
                logging.getLogger(__name__).exception("NQ 2.6 scanner unavailable")
            self.reset()
            self.status = "error"
        return None

    def review(self, facts: Bar, at: datetime, model: str | None, action: str, approved: bool) -> None:
        self.seen.add((facts["kind"], facts["impulse_at"]))
        self.reviewed_at = facts["confirmed_at"]
        if self.tape is not None:
            self.reviewed_levels[facts["level"]] = facts["impulse_at"] + PERIOD + LIFETIME
        self.items = [v for v in self.items if self._unused(v)]
        self.last_review = {**facts, "at": at.isoformat(), "action": action, "model": model, "approved": approved}
        self.status = "reviewed"

    def state(self, last: float | None, at: float | None = None) -> Bar:
        nearest = sorted(self.items, key=lambda v: abs(v.level - (last or 0)))[:4]
        return {"enabled": self.enabled, "mode": self.mode, "touch_points": ZONE,
                "max_distance_points": DYNAMIC_DISTANCE if self.mode == "dynamic_ticks" else MAX_DISTANCE,
                "tick_ready": self.tape is not None and at is not None and self.tape.ready(at),
                "status": self.status, "levels": [asdict(v) for v in nearest],
                "last_review": self.last_review}
