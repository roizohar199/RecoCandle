"""Prior cash-session volume value and closed-bar auction confirmations."""

import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .contracts import Tick
from .market import Market
from .ninjatrader_ticks import session_volume
from .prior_high import NY, _previous, _session
from .structure_setups import StructureEntry

TICK_CACHE = Path.home() / "Documents/NinjaTrader 8/db/tick"


@dataclass(frozen=True)
class ValueArea:
    day: date
    low: int
    poc: int
    high: int


def value_area(day: date, histogram: Counter[int]) -> ValueArea:
    bottom, top = min(histogram), max(histogram)
    poc = min(histogram, key=lambda row: (-histogram[row], abs(2 * row - bottom - top), row))
    low = high = poc
    covered = histogram[poc]
    target = 7 * histogram.total()
    while 10 * covered < target:
        left = histogram[low - 1] if low > bottom else -1
        right = histogram[high + 1] if high < top else -1
        if left >= right:
            low -= 1
            covered += left
        else:
            high += 1
            covered += right
    return ValueArea(day, low, poc, high)


class DaltonValue:
    def __init__(self, market: Market, path: Path | None):
        self.contract = market.contract
        self.path = path
        self.area: ValueArea | None = None
        self.day: date | None = None
        self.hours: tuple[int, int] | None = None
        self.rows: Counter[int] = Counter()
        self.buckets: set[int] = set()
        self.recent: dict[int, Counter[int]] = {}
        self.finalized = False
        self.cache_error = False
        if path is not None:
            try:
                instrument, expiry, session, low, poc, high = json.loads(path.read_text(encoding="utf-8"))
                day = date.fromisoformat(session)
                if (instrument == self.contract.instrument and expiry == self.contract.contract_expiry
                        and _session(day) and all(type(row) is int for row in (low, poc, high))
                        and 0 < low <= poc <= high):
                    self.area = ValueArea(day, low, poc, high)
                else:
                    self.cache_error = True
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError):
                self.cache_error = True

    def reset(self) -> None:
        self.rows.clear()
        self.buckets.clear()
        self.recent.clear()

    def _finalize(self) -> None:
        if self.finalized or self.day is None or self.hours is None:
            return
        self.finalized = True
        if len(self.buckets) != (self.hours[1] - self.hours[0]) // 15:
            return
        self._publish(value_area(self.day, self.rows))

    def _publish(self, area: ValueArea) -> None:
        if self.area is not None and self.area.day > area.day:
            return
        self.area = area
        if self.path is None:
            return
        try:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps([self.contract.instrument, self.contract.contract_expiry,
                                             area.day.isoformat(), area.low, area.poc, area.high]),
                                 encoding="utf-8")
            temporary.replace(self.path)
            self.cache_error = False
        except OSError:
            self.cache_error = True

    async def restore_previous(self, today: date, root: Path = TICK_CACHE) -> None:
        previous = _previous(today)
        if self.path is None or previous is None or (self.area and self.area.day >= previous):
            return
        hours = _session(previous)
        if hours is None:
            return
        try:
            rows = await asyncio.to_thread(session_volume, root, self.contract, *hours)
        except FileNotFoundError:
            return
        except (OSError, ValueError, OverflowError):
            self.cache_error = True
            return
        if rows and (self.day is None or _previous(self.day) == previous):
            self._publish(value_area(previous, rows))

    async def refresh_history(self) -> None:
        while True:
            await asyncio.sleep(60)
            await self.restore_previous(self.day or datetime.now(NY).date())

    def prior_levels(self) -> dict[str, float]:
        area = self.prior()
        if area is None:
            return {}
        tick = self.contract.tick_size
        return {"prior_val": area.low * tick, "prior_vpoc": area.poc * tick, "prior_vah": area.high * tick}

    def apply(self, tick: Tick) -> None:
        second = int(tick.timestamp.timestamp())
        day = tick.timestamp.astimezone(NY).date()
        if day != self.day:
            self._finalize()
            self.reset()
            self.day, self.hours = day, _session(day)
            self.finalized = False
        if self.hours is None or second < self.hours[0]:
            return
        if second >= self.hours[1]:
            self._finalize()
            return
        bucket = second - second % 15
        row = round(tick.last / self.contract.tick_size)
        if bucket not in self.recent:
            self.recent = {at: values for at, values in self.recent.items() if at >= bucket - 60}
            self.recent[bucket] = Counter()
        self.recent[bucket][row] += tick.volume
        self.rows[row] += tick.volume
        self.buckets.add(bucket)

    def prior(self) -> ValueArea | None:
        if self.day is not None and self.area is not None and self.area.day == _previous(self.day):
            return self.area
        return None

    def context(self, market: Market, price: float) -> dict:
        """Location evidence for the model, including when prior value is unavailable."""
        tick = self.contract.tick_size
        area = self.prior()
        references = {"session_low": market.low, "session_high": market.high}
        stamp = market.tick.timestamp.timestamp() if market.tick is not None else 0
        if market.opening is not None and self.hours is not None and stamp >= self.hours[0] + 15 * 60:
            references.update(opening_range_high=market.opening[0], opening_range_low=market.opening[1])
        closed = [bar for bar in list(market.bars["1m"])[-22:] if bar.time + 60 <= stamp]
        for before, swing, after in zip(closed, closed[1:], closed[2:]):
            if after.time - before.time != 120:
                continue
            if swing.high > max(before.high, after.high):
                references["confirmed_1m_resistance"] = swing.high
            if swing.low < min(before.low, after.low):
                references["confirmed_1m_support"] = swing.low
        references.update(self.prior_levels())
        near = {name: {"price": level, "distance_ticks": round((price - level) / tick)}
                for name, level in references.items() if level > 0 and abs(price - level) <= 8 * tick}
        at_boundary = any(name != "prior_vpoc" for name in near)
        row = round(price / tick)
        return {"price": price, "prior_value_session": area.day.isoformat() if area else None,
                "prior_value_position": (
                    "unavailable" if area is None else "below" if row < area.low else
                    "above" if row > area.high else "inside"),
                "nearest_references": near, "profile": "volume",
                "location": ("near_boundary" if at_boundary else "value_center" if "prior_vpoc" in near
                             else "away_from_known_levels" if area else "prior_value_unavailable")}

    def candidates(self, market: Market) -> list[StructureEntry]:
        area, trade = self.prior(), market.tick
        bars = list(market.bars["15s"])[-6:]
        if area is None or trade is None or self.hours is None or len(bars) < 4:
            return []
        current = bars[-1].time
        if not self.hours[0] + 45 <= current < self.hours[1]:
            return []
        if any(bar.time != current - 15 * (len(bars) - 1 - i) for i, bar in enumerate(bars)):
            return []
        previous, first, second = bars[-4:-1]
        tick = self.contract.tick_size
        result: list[StructureEntry] = []
        if first.time not in self.recent or second.time not in self.recent:
            return result
        volumes = self.recent[first.time] + self.recent[second.time]
        for sign, boundary in ((1, area.high), (-1, area.low)):
            level = boundary * tick
            beyond = sum(size for row, size in volumes.items() if (row - boundary) * sign >= 1)
            if (area.low * tick <= previous.close <= area.high * tick
                    and all((bar.close - level) * sign >= tick for bar in (first, second))
                    and 5 * beyond >= 3 * volumes.total()):
                result.append(StructureEntry("dalton_acceptance", "BUY" if sign == 1 else "SELL",
                                             first.time, current, level, level, level))
            if not all(area.low * tick <= bar.close <= area.high * tick
                       and (bar.close - level) * sign <= -tick for bar in (first, second)):
                continue
            excursion = next((bar for bar in reversed(bars[-6:-3])
                              if bar.time >= self.hours[0] and
                              ((bar.high if sign == 1 else bar.low) - level) * sign >= tick), None)
            if excursion is None or excursion.time not in self.recent:
                continue
            # One outside close may fail. Two outside closes belong to a separate
            # accepted-auction failure and do not create a rejection entry.
            lead = [bar for bar in bars[:-3] if bar.time <= excursion.time]
            if any(all((bar.close - level) * sign >= tick for bar in (a, b))
                   for a, b in zip(lead, lead[1:])):
                continue
            result.append(StructureEntry("dalton_rejection", "SELL" if sign == 1 else "BUY",
                                         excursion.time, current, level, level, level))
        return result
