"""Rebuild the chart's ROI v11 candidates exclusively from local Last prints."""
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import sys

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "apps/api"))
sys.path.insert(0, str(HERE.parent / "nq-mnq-bot-edge/2026-12-17/formula26/additional_days/source"))
from aht.absorption import AbsorptionTracker, MIN_DELTA, TOLERANCE_TICKS
from decode_nt import decode, SECOND

NY = ZoneInfo("America/New_York")
TICKS = np.dtype([("stamp", "i8"), ("last", "i4"), ("size", "i8"), ("bid", "i4"), ("ask", "i4")])
ROLLOVER = date(2026, 12, 10)


def iso(stamp):
    return datetime.fromtimestamp(stamp / SECOND, NY).isoformat(timespec="microseconds")


def sessions(source):
    grouped = defaultdict(list)
    for symbol in ("NQ 12-26", "NQ 03-27"):
        for path in sorted((source / symbol).glob("*.Last.ncd")):
            first = next(decode(path))
            local = datetime.fromtimestamp(first.stamp / SECOND, NY)
            day = local.date() + timedelta(days=int(local.hour >= 18))
            if (day < ROLLOVER) == (symbol == "NQ 12-26"):
                grouped[day].append(path)
    for day, paths in sorted(grouped.items()):
        start = datetime.combine(day - timedelta(days=1), datetime.min.time(), NY).replace(hour=18)
        end = datetime.combine(day, datetime.min.time(), NY).replace(hour=17)
        expected = list(range(18, 24)) + list(range(17))
        hours = [datetime.fromtimestamp(next(decode(p)).stamp / SECOND, NY).hour for p in paths]
        yield day.isoformat(), paths, int(start.timestamp()) * SECOND, int(end.timestamp()) * SECOND, hours == expected


def load(paths):
    tape = np.concatenate([np.fromiter(decode(p), dtype=TICKS) for p in paths])
    if np.any(np.diff(tape["stamp"]) < 0) or np.any(tape["bid"] > tape["ask"]):
        raise ValueError("Invalid or unordered quotes")
    return tape


class ChartTracker(AbsorptionTracker):
    """Use the bot's pivots and state machine, retaining the indicator's first qualifying row."""
    def _close(self, candle):
        self.events = []
        super()._close(candle)

    def _evaluate(self, direction, bar, previous, close, high, low):
        setup = self.setups.get(direction)
        rows = self.rows
        if setup and setup.rejection is None:
            for price, row in rows.items():
                if (not row.unclassified and abs(price - setup.level) <= TOLERANCE_TICKS
                        and direction * (row.bid - row.ask) >= MIN_DELTA):
                    self.rows = {price: row}
                    break
        try:
            event = super()._evaluate(direction, bar, previous, close, high, low)
        finally:
            self.rows = rows
        if event:
            self.events.append(event)
        return event


def candidates(tape, day, symbol, start):
    tracker = ChartTracker(.25)
    tick = SimpleNamespace()
    previous = None
    ranges = deque(maxlen=14)
    depths = {}
    time = tape["stamp"]
    bucket = time // (60 * SECOND)
    edges = np.r_[0, np.flatnonzero(np.diff(bucket)) + 1, len(tape)]
    for left, right in zip(edges[:-1], edges[1:]):
        minute = int(bucket[left]) * 60
        if previous and minute != previous.time + 60:
            ranges.clear()
            depths.clear()
        bar = SimpleNamespace(time=minute)
        tracker.events = []
        for i, (last, size, bid, ask) in enumerate(zip(
                tape["last"][left:right].tolist(), tape["size"][left:right].tolist(),
                tape["bid"][left:right].tolist(), tape["ask"][left:right].tolist())):
            tick.last = last / 4
            tick.volume = size
            tick.bid, tick.ask = bid / 4, ask / 4
            tracker.apply(tick, bar, previous)
            if i == 0:
                stamp = int(time[left])
                for event in tracker.events:
                    if event.confirmed_at != minute:
                        raise ValueError("Unclosed candle")
                    sign = 1 if event.side == "BUY" else -1
                    yield dict(id=f"{day}-{minute}-{event.side}", day=day, symbol=symbol,
                               side=event.side, stamp=stamp, confirmed_at=minute, retest_at=event.retest_at,
                               level=event.level, rejection=event.rejection_extreme, close=event.confirmation_close,
                               delta=event.absorption_delta, atr14=sum(ranges) / 14 if len(ranges) == 14 else None,
                               depth_ticks=depths[sign, event.retest_at], elapsed_s=stamp / SECOND - event.retest_at,
                               session_hour=(stamp - start) / (3600 * SECOND),
                               spread_ticks=ask - bid,
                               distance_ticks=sign * (last - round(event.level * 4)),
                               actionable=bool(event.actionable(tick, stamp / SECOND)))
        prices = tape["last"][left:right]
        bar.high, bar.low, bar.close = int(prices.max()) / 4, int(prices.min()) / 4, int(prices[-1]) / 4
        prior = previous.close if previous and previous.time + 60 == minute else bar.close
        ranges.append(max(bar.high, prior) - min(bar.low, prior))
        for direction, setup in tracker.setups.items():
            if setup.retest_at == minute and previous:
                extreme = previous.low if direction == 1 else previous.high
                depths[direction, minute] = direction * (setup.level - round(extreme * 4))
        previous = bar
