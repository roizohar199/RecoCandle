"""Authenticated NinjaTrader chart warm-up, isolated from live ticks and order guards."""
from collections import defaultdict
from datetime import UTC, datetime
from itertools import islice
from typing import Any
from uuid import uuid4

from pydantic import Field, model_validator

from .contracts import TIMEFRAMES, Candle, Contract, Model, PositivePrice
from .market import Market
from .vision import ChartInput

_FRAMES = ("1m", "5m", "15m", "1h")
_MAX_MINUTES = 720
_MAX_LOOKBACK = 7 * 24 * 3600


class ClosedMinute(Model):
    time: int = Field(strict=True, ge=1_000_000_000, le=9_999_999_999, multiple_of=60)
    open: PositivePrice
    high: PositivePrice
    low: PositivePrice
    close: PositivePrice
    volume: int = Field(strict=True, gt=0, le=1_000_000_000)

    @model_validator(mode="after")
    def price_range(self) -> "ClosedMinute":
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("Invalid minute OHLC")
        return self


class HistoryBatch(Model):
    contract: Contract
    request_id: str = Field(pattern=r"^[a-f0-9]{32}\.[0-9]{10}$")
    minutes: list[ClosedMinute] = Field(min_length=1, max_length=_MAX_MINUTES)

    @model_validator(mode="after")
    def ordered(self) -> "HistoryBatch":
        last = 0
        for bar in self.minutes:
            if bar.time <= last or not all(self.contract.aligned(p) for p in (bar.open, bar.high, bar.low, bar.close)):
                raise ValueError("Expected unique chronological bars on the instrument tick grid")
            last = bar.time
        return self


def _closed(minutes: list[ClosedMinute], interval: int, live_start: float) -> list[Candle]:
    groups: dict[int, list[ClosedMinute]] = defaultdict(list)
    for bar in minutes:
        start = bar.time // interval * interval
        if start < live_start:
            groups[start].append(bar)
    # Unique, minute-aligned times make this count a full continuity check.
    # OHLCV cannot recover true trade VWAP. Zero denotes missing VWAP in the renderer and idea engine.
    return [
        Candle(time=start, open=group[0].open, high=max(b.high for b in group),
               low=min(b.low for b in group), close=group[-1].close,
               volume=sum(b.volume for b in group), vwap=0.0)
        for start, group in groups.items() if len(group) == interval // 60
    ]


class CandleHistory:
    """One instance per live stream. No write path to Market or the execution state."""

    def __init__(self) -> None:
        self._session = uuid4().hex
        self._through = 0
        self._bars: dict[str, list[Candle]] = {key: [] for key in _FRAMES}

    @staticmethod
    def _cutoff(market: Market) -> int:
        if market.coverage_started_at is None or market.tick is None:
            return 0
        live = market.coverage_started_at.timestamp()
        last = market.tick.timestamp.timestamp()
        cutoff = int(live) // 60 * 60
        # The first live candle on each timeframe normally starts part-way through.
        # Request that candle once it closes, never the open bar or a fabricated partial 15s bar.
        for frame in _FRAMES:
            interval = TIMEFRAMES[frame]
            start = int(live) // interval * interval
            if start < live and start + interval <= last:
                cutoff = max(cutoff, start + interval)
        return cutoff

    def request_id(self, market: Market) -> str | None:
        cutoff = self._cutoff(market)
        return f"{self._session}.{cutoff}" if cutoff > self._through else None

    def accept(self, batch: HistoryBatch, market: Market, now: datetime) -> int:
        if (market.coverage_started_at is None or batch.contract != market.contract
                or batch.request_id != self.request_id(market)):
            raise ValueError("Wrong contract, stale request or no live NinjaTrader stream")
        cutoff = self._cutoff(market)
        last = batch.minutes[-1].time + 60
        if (last > min(cutoff, now.timestamp()) or batch.minutes[0].time < cutoff - _MAX_LOOKBACK
                or last < cutoff - 4 * 24 * 3600):
            raise ValueError("Historical chart is outside the requested closed interval")
        live = market.coverage_started_at.timestamp()
        for frame in _FRAMES:
            # Keep earlier confirmed candles; supplements may only fill holes.
            bars = {b.time: b for b in self._bars[frame]}
            for bar in _closed(batch.minutes, TIMEFRAMES[frame], live):
                bars.setdefault(bar.time, bar)
            self._bars[frame] = [bars[t] for t in sorted(bars)]
        self._through = cutoff
        return len(batch.minutes)

    def ready(self, market: Market) -> bool:
        return len(market.bars["1m"]) >= 2 or (market.tick is not None and len(self._bars["1m"]) >= 2)

    def status(self) -> dict[str, Any]:
        counts = {frame: len(bars) for frame, bars in self._bars.items()}
        all_bars = [(b.time, TIMEFRAMES[k]) for k, bars in self._bars.items() for b in bars[-1:]]
        start = min((bars[0].time for bars in self._bars.values() if bars), default=0)
        through = max((t + interval for t, interval in all_bars), default=0)
        return {
            "status": ("waiting" if not self._through else "loaded" if min(counts.values()) >= 2 else "partial"),
            "minutes": counts["1m"], "closed_bars": counts,
            "from_utc": datetime.fromtimestamp(start, UTC).isoformat() if start else None,
            "through_utc": datetime.fromtimestamp(through, UTC).isoformat() if through else None,
        }

    def _combine(self, market: Market, frames: tuple[str, ...], limit: int, *, model: bool) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {}
        coverage = market.coverage_started_at
        for frame in frames:
            seed = self._bars.get(frame, [])
            # The UI may display its partial live candle. For decisions the first
            # partial bar is omitted unless a complete closed NT replacement arrived.
            live = list(islice(reversed(market.bars[frame]), limit))
            live.reverse()
            if model and coverage is not None:
                live = [bar for bar in live if bar.time >= coverage.timestamp()]
            elif seed:
                live = [bar for bar in live if bar.time > seed[-1].time]
            bars = (seed[-limit:] + live)[-limit:]
            result[frame] = [bar.model_dump() for bar in bars]
        return result

    def chart_data(self, market: Market, frames: tuple[str, ...], limit: int) -> dict[str, list[dict[str, Any]]]:
        if not self._through:
            return market.chart_data(frames, limit)
        return self._combine(market, frames, limit, model=False)

    def chart(self, market: Market, frames: tuple[str, ...], limit: int) -> ChartInput:
        start = market.coverage_started_at
        contract = market.contract
        label = f"{contract.instrument} {contract.contract_expiry}"
        if not self._through:
            return ChartInput(market.chart_data(frames, limit), label, {}, start.timestamp() if start else None)
        data = self._combine(market, frames, limit, model=True)
        coverage = min((bars[0]["time"] for bars in data.values() if bars),
                       default=start.timestamp() if start else None)
        return ChartInput(data, label, {}, coverage)
