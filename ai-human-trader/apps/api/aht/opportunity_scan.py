"""Local chart changes worth asking the model about. No orders, approvals or network calls."""
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from math import isfinite
from typing import Any, Literal

from .contracts import TIMEFRAMES, BookQuote, Candle
from .market import Market
from .setup_breakouts import (
    SHORT_CONFIRMATION_SECONDS,
    SHORT_CONTEXT_BARS,
    higher_timeframe_breakouts,
    short_breakout_confirmations,
)
from .vision import ChartInput

Frames = dict[str, list[dict[str, Any]]]
_Key = tuple[str, str, str]
_LONGER = ("15m", "5m", "1m")
PENDING_SECONDS = 8


@dataclass(frozen=True)
class Opportunity:
    """A review hint. bar_time identifies the candle by its opening UTC epoch second."""

    setup: Literal["breakout", "sweep"]
    frame: str
    side: str
    bar_time: int
    level: float
    detected_at: str

    @property
    def key(self) -> _Key:
        return self.setup, self.frame, self.side


SCANNER_INSTRUCTION = (
    " Assess the side and level in quote.scanner_context first as an unverified candidate. "
    "A sweep is a breach and return inside the range. Forming bars cannot confirm a close. "
    "Consider the trigger level, the most recent closed 15s candle and any 5m conflict. "
    "Decide independently across all frames. Explain the decisive evidence. WAIT or a different setup is valid."
)


def scanner_context(charts: ChartInput, quote: dict[str, Any], *, setup: str, frame: str,
                    side: str, bar_time: int, level: float) -> dict[str, Any] | None:
    """Facts from this snapshot only. Never infer a close from a provisional or missing bar."""
    if (frame not in (*_LONGER, "15s") or side not in ("BUY", "SELL")
            or setup not in ("breakout", "sweep") or (setup == "sweep" and frame != "15s")
            or type(bar_time) is not int or bar_time % TIMEFRAMES[frame]
            or type(level) not in (int, float) or not isfinite(level) or level <= 0 or level % .25):
        return None
    at = datetime.fromisoformat(quote["timestamp"]).timestamp()
    width = TIMEFRAMES[frame]
    age = at - (bar_time + width)
    if (bar_time > at or (frame == "15s" and age > SHORT_CONFIRMATION_SECONDS)
            or (frame != "15s" and age >= PENDING_SECONDS)):
        return None
    closed = age >= 0
    if frame == "15s" and not closed:
        return None

    def closes(key: str) -> dict[int, float]:
        # Match the observer's minimum coverage even during startup and history warm-up.
        values = {b["time"]: b["close"] for b in charts.frames.get(key, [])
                  if b["time"] + TIMEFRAMES[key] <= at
                  and (charts.coverage_started_at is None or b["time"] >= charts.coverage_started_at)}
        return values if len(values) >= 2 or charts.coverage_started_at is None else {}

    result: dict[str, Any] = dict(setup=setup, frame=frame, side=side, bar_time=bar_time, level=level,
                                  bar_state="closed" if closed else "forming")
    if closed and (price := closes(frame).get(bar_time)) is not None:
        result["trigger_close"] = price
    latest = closes("15s").get(int(at) // 15 * 15 - 15)
    if latest is not None:
        result["last_closed_15s"] = latest
    boundary = int(at) // 300 * 300
    slow = closes("5m")
    if boundary - 600 in slow and boundary - 300 in slow:
        result["closed_5m_old_to_new"] = [slow[boundary - 600], slow[boundary - 300]]
    price_side = "ask" if side == "BUY" else "bid"
    if quote.get(price_side) is not None:
        result[price_side + "_minus_level_points"] = quote[price_side] - level
    return result


def _short_bars(market: Market, boundary: int, coverage: float) -> list[Candle]:
    """Only complete, consecutive live 15s candles. Never infer these from minutes."""
    result: list[Candle] = []
    for bar in islice(reversed(market.bars["15s"]), 1, SHORT_CONTEXT_BARS):
        if bar.time < coverage or bar.time != boundary - (len(result) + 1) * 15:
            break
        result.append(bar)
    return result[::-1]


def _closed(market: Market, history: Frames, frame: str, boundary: int, coverage: float) -> list[dict[str, Any]]:
    """Prior range only. Native, fully observed bars supersede the history overlay."""
    width = TIMEFRAMES[frame]
    bars = {b["time"]: b for b in history.get(frame, ()) if b["time"] < boundary}
    for live in islice(reversed(market.bars[frame]), 1, 6):
        if live.time < coverage:
            break
        bars[live.time] = {"time": live.time, "high": live.high, "low": live.low, "close": live.close}
    result = []
    for i in range(1, 6):
        if (bar := bars.get(boundary - i * width)) is None:
            break
        result.append(bar)
    return result[::-1]


class OpportunityScanner:
    """One wake per candle, direction and pattern. Discard with the market on discontinuity."""

    def __init__(self, *, max_distance: float = 4.0, max_quote_age: float = 4.0,
                 max_future_lead: float = 0.0) -> None:
        self.max_distance = max_distance
        self.max_quote_age = max_quote_age
        self.max_future_lead = max_future_lead
        self._history: Frames = {}
        self._seen: dict[_Key, int] = {}
        self._pending: dict[_Key, Opportunity] = {}

    def _matches(self, market: Market, now: datetime, frames: Frames | None) -> Iterator[Opportunity]:
        trade, book = market.tick, market.book
        if trade is None or book is None or market.coverage_started_at is None:
            return
        at = trade.timestamp.timestamp()
        if frames is not None:
            # Safe to provide the filtered model frames just on history refresh and minute rolls.
            self._history = {f: [b for b in frames.get(f, [])[-6:] if b["time"] + TIMEFRAMES[f] <= at]
                             for f in _LONGER}
        oldest = book.oldest_side if isinstance(book, BookQuote) else book.timestamp
        if (book.bid is None or book.ask is None or
                any(not -self.max_future_lead <= (now - t).total_seconds() <= self.max_quote_age
                    for t in (trade.timestamp, book.timestamp, oldest))):
            return

        size = market.contract.tick_size
        last, ask, bid = trade.last, book.ask, book.bid
        coverage = market.coverage_started_at.timestamp()
        detected = now.astimezone(UTC).isoformat()

        def holds(side: str, level: float) -> bool:
            sign = 1 if side == "BUY" else -1
            price = ask if side == "BUY" else bid
            return sign * (last - level) >= size and size <= sign * (price - level) <= self.max_distance

        short = _short_bars(market, int(at) // 15 * 15, coverage)
        for side, event in short_breakout_confirmations(short, at, last, size).items():
            if holds(side, event.level):
                yield Opportunity("breakout", "15s", side, event.bar_closed_at - 15, event.level, detected)

        # A breach of the preceding three bars that closed back inside the range.
        if len(short) >= 4:
            previous, bar = short[-4:-1], short[-1]
            top, floor = max(b.high for b in previous), min(b.low for b in previous)
            if floor < bar.close < top and floor < last < top:
                if bar.low < floor and bar.high <= top and holds("BUY", floor):
                    yield Opportunity("sweep", "15s", "BUY", bar.time, floor, detected)
                if bar.high > top and bar.low >= floor and holds("SELL", top):
                    yield Opportunity("sweep", "15s", "SELL", bar.time, top, detected)

        # Match the model router's forming 5m / 15m breakouts. The active close always
        # comes from the live trade, even when prior levels came from history.
        ranges: Frames = {}
        for frame in _LONGER:
            width = TIMEFRAMES[frame]
            boundary = int(at) // width * width
            bars = _closed(market, self._history, frame, boundary, coverage)
            if len(bars) < (3 if frame == "1m" else 2):
                continue
            # A batch can straddle the rollover. Also recognize a just-confirmed break,
            # keyed to the original forming candle so it cannot generate a second call.
            if at - boundary < PENDING_SECONDS and len(bars) >= 4:
                prior = bars[-4:-1] if frame == "1m" else bars[:-1]
                hi, lo = max(b["high"] for b in prior), min(b["low"] for b in prior)
                closed = bars[-1]
                if closed["close"] > hi and holds("BUY", hi):
                    yield Opportunity("breakout", frame, "BUY", closed["time"], hi, detected)
                elif closed["close"] < lo and holds("SELL", lo):
                    yield Opportunity("breakout", frame, "SELL", closed["time"], lo, detected)
            if frame != "1m":
                ranges[frame] = bars[-4:] + [{"time": boundary, "close": last}]
            else:
                for direction, level in (("BUY", max(b["high"] for b in bars[-3:])),
                                         ("SELL", min(b["low"] for b in bars[-3:]))):
                    if holds(direction, level):
                        yield Opportunity("breakout", frame, direction, boundary, level, detected)

        for frame, opening, direction in sorted(higher_timeframe_breakouts(ChartInput(ranges, "", {}))):
            prior = ranges[frame][:-1]
            level = max(b["high"] for b in prior) if direction == "BUY" else min(b["low"] for b in prior)
            if holds(direction, level):
                yield Opportunity("breakout", frame, direction, opening, level, detected)

    def update(self, market: Market, now: datetime, *, frames: Frames | None = None) -> bool:
        """Scan at ingestion. A single wake covers simultaneous timeframe matches."""
        current = {event.key: event for event in self._matches(market, now, frames)}
        self._prune(current, now)
        wake = False
        for key, event in current.items():
            if event.bar_time > self._seen.get(key, -1):
                self._seen[key] = event.bar_time
                self._pending[key] = event
                wake = True
        return wake

    def _prune(self, current: dict[_Key, Opportunity], now: datetime) -> None:
        for key, event in list(self._pending.items()):
            match = current.get(key)
            if (match is None or (match.bar_time, match.level) != (event.bar_time, event.level)
                    or not 0 <= (now - datetime.fromisoformat(event.detected_at)).total_seconds() < PENDING_SECONDS):
                del self._pending[key]

    def pending(self, market: Market, now: datetime, *, frames: Frames | None = None) -> Opportunity | None:
        """Recheck the latest price, book and original deadline before requesting analysis."""
        if self._pending:
            self._prune({e.key: e for e in self._matches(market, now, frames)}, now)
        return next(iter(self._pending.values()), None)

    def consume(self, opportunity: Opportunity, *, cutoff_at: datetime | None = None) -> None:
        """Retire the reviewed snapshot only. New triggers can arrive during model I/O."""
        cutoff = cutoff_at or datetime.fromisoformat(opportunity.detected_at)
        for key, event in list(self._pending.items()):
            if datetime.fromisoformat(event.detected_at) <= cutoff:
                del self._pending[key]
