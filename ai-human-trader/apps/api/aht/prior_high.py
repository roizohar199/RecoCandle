"""NQ prior-RTH-high short, evaluated independently of model decisions.

Matches the forward-sweep study's first qualifying minute and its two already
closed 15-second bars. There is no order or account access in this module.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

from .contracts import Candle, Contract
from .market import Market

NY = ZoneInfo("America/New_York")
TICK = 0.25
MAX_AGE = 8
# Frozen NY cash calendar from forward-sweep/native_feed.py. No guessing outside it.
CLOSED = set("""
    2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19
    2026-07-03 2026-09-07 2026-11-26 2026-12-25
    2027-01-01 2027-01-18 2027-02-15 2027-03-26 2027-05-31 2027-06-18
    2027-07-05 2027-09-06 2027-11-25 2027-12-24
""".split())
EARLY = {"2026-11-27", "2026-12-24", "2027-11-26"}


def _session(day: date) -> tuple[int, int] | None:
    if day.year not in (2026, 2027) or day.weekday() >= 5 or day.isoformat() in CLOSED:
        return None
    start = int(datetime.combine(day, time(9, 30), NY).timestamp())
    return start, start + (210 if day.isoformat() in EARLY else 390) * 60


def _previous(day: date) -> date | None:
    day -= timedelta(days=1)
    while day.year >= 2026 and _session(day) is None:
        day -= timedelta(days=1)
    return day if day.year >= 2026 else None


def _expiry(day: date) -> str:
    # The study switches dated contracts on Monday of quarterly expiration week.
    for month in (3, 6, 9, 12):
        first = date(day.year, month, 1)
        roll = first + timedelta(days=(4 - first.weekday()) % 7 + 10)
        if day < roll:
            return f"{day.year}-{month:02d}"
    return f"{day.year + 1}-03"


@dataclass(frozen=True)
class PriorHighSignal:
    session: str
    closed_at: datetime
    previous_high: float
    previous_low: float
    sweep_high: float
    close: float
    prior_15s_low: float

    @property
    def reason(self) -> str:
        return (f"שורט בפריצת שווא של שיא אתמול {self.previous_high:.2f}. "
                f"נר הדקה הגיע ל־{self.sweep_high:.2f} ונסגר ב־{self.close:.2f}. "
                f"נר 15 השניות האחרון נסגר מתחת לשפל הקודם {self.prior_15s_low:.2f}.")


@dataclass(frozen=True)
class _Range:
    day: date
    low: float
    high: float


# Frozen from the 390 verified minutes of CME_MINI:NQH2027, not the December
# lead contract. The test checks both the source hash and the complete session.
MARCH_SEED = _Range(date(2026, 12, 11), 26_236.75, 26_797.00)


def _valid_price(price: float) -> bool:
    return isfinite(price) and 0 < price <= 10_000_000 and price % TICK == 0


def _valid_bar(bar: Candle) -> bool:
    return (all(_valid_price(p) for p in (bar.open, bar.high, bar.low, bar.close))
            and bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high)


def _completed(market: Market, day: date) -> _Range | None:
    hours = _session(day)
    if hours is None or market.coverage_started_at is None or market.tick is None:
        return None
    start, end = hours
    if market.coverage_started_at.timestamp() > start or market.tick.timestamp.timestamp() < end:
        return None
    bars = [b for b in market.bars["1m"] if start <= b.time < end]
    if len(bars) != (end - start) // 60 or any(
        b.time != start + i * 60 or not _valid_bar(b) for i, b in enumerate(bars)
    ):
        return None
    return _Range(day, min(b.low for b in bars), max(b.high for b in bars))


class PriorHighDetector:
    """Call update after every accepted NinjaTrader batch, even while disarmed.

    The Market buffers hold more than one complete RTH session of minutes.
    Keep only the last complete range across restarts. Never resume a partial
    session as though it contained today's first sweep.
    """

    def __init__(self, contract: Contract, *, state_path: Path | None = None) -> None:
        self.contract = contract
        self._path = state_path
        self._range: _Range | None = None
        self._market: Market | None = None
        self._boundary: int | None = None
        self._signal: PriorHighSignal | None = None
        self._first_day: date | None = None
        self.status = "waiting_for_quotes"
        self.cache_error = False
        if state_path is not None:
            try:
                record = json.loads(state_path.read_text(encoding="utf-8"))
                payload = record["payload"]
                if hashlib.sha256(payload.encode()).hexdigest() != record["sha256"]:
                    raise ValueError("Invalid range checksum")
                expiry, session, low, high = json.loads(payload)
                day = date.fromisoformat(session)
                if not _session(day) or not _valid_price(low) or not _valid_price(high) or low > high:
                    raise ValueError("Invalid session range")
                if expiry == contract.contract_expiry:
                    self._range = _Range(day, low, high)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
                self.cache_error = True

    def _save(self, levels: _Range) -> None:
        self._range = levels
        if self._path is None:
            return
        payload = json.dumps([self.contract.contract_expiry, levels.day.isoformat(), levels.low, levels.high])
        record = {"payload": payload, "sha256": hashlib.sha256(payload.encode()).hexdigest()}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(record), encoding="utf-8")
            tmp.replace(self._path)
            self.cache_error = False
        except OSError:
            self.cache_error = True

    def update(self, market: Market) -> None:
        tick = market.tick
        if market.contract != self.contract or tick is None or market.coverage_started_at is None:
            self._signal = self._market = self._boundary = None
            self.status = "wrong_contract" if market.contract != self.contract else "waiting_for_quotes"
            return
        now = tick.timestamp.astimezone(NY)
        boundary = int(now.timestamp()) // 60 * 60
        if self._signal and (tick.timestamp - self._signal.closed_at).total_seconds() > MAX_AGE:
            self._signal = None
            self.status = "expired"
        if self._market is market and self._boundary == boundary:
            return
        # A different Market means the bridge reported a discontinuity.
        if self._market is not market and self._signal is not None:
            self._signal = None
            self.status = "incomplete_session"
        self._market, self._boundary = market, boundary
        day = now.date()
        if day.year not in (2026, 2027):
            self.status = "calendar_unavailable"
            return
        if (self.contract.instrument != "NQ" or self.contract.tick_size != TICK
                or self.contract.point_value != 20 or self.contract.contract_expiry != _expiry(day)):
            self.status = "wrong_contract"
            return
        hours = _session(day)
        if hours is None or boundary < hours[0]:
            self.status = "outside_session"
            return
        start, end = hours
        if boundary >= end:
            if not self._range or self._range.day != day:
                complete = _completed(market, day)
                if complete is not None:
                    self._save(complete)
            self.status = "cache_error" if self.cache_error else "outside_session"
            return
        if self._first_day == day:
            return
        previous = _previous(day)
        if previous is None:
            self.status = "calendar_unavailable"
            return
        if self._range is None or self._range.day != previous:
            available = _completed(market, previous)
            if available is not None:
                self._save(available)
        levels = self._range if self._range and self._range.day == previous else None
        if previous == MARCH_SEED.day and self.contract.contract_expiry == "2027-03":
            if levels is not None and levels != MARCH_SEED:
                self.status = "conflicting_previous"
                return
            levels = MARCH_SEED
        if levels is None:
            self.status = "cache_error" if self.cache_error else "insufficient_previous"
            return
        if market.coverage_started_at.timestamp() > start:
            self.status = "incomplete_session"
            return
        search_end = min(start + 360 * 60, end - 60)
        bars = {b.time: b for b in market.bars["1m"] if start <= b.time < boundary}
        for minute in range(start, min(boundary, search_end), 60):
            bar = bars.get(minute)
            if bar is None or not _valid_bar(bar):
                self.status = "incomplete_session"
                return
            if (minute >= start + 5 * 60 and levels.low <= bar.open <= levels.high
                    and bar.high >= levels.high + TICK and bar.low >= levels.low
                    and levels.low <= bar.close <= levels.high - TICK):
                self._first_day = day
                self._confirm(market, bar, levels, day, now)
                return
        self.status = "no_signal" if boundary >= search_end else "watching"

    def _confirm(self, market: Market, bar: Candle, levels: _Range, day: date, now: datetime) -> None:
        close = bar.time + 60
        if now.timestamp() - close > MAX_AGE:
            self.status = "expired"
            return
        pair = [b for b in market.bars["15s"] if close - 30 <= b.time < close]
        if (len(pair) != 2 or pair[0].time != close - 30 or pair[1].time != close - 15
                or not all(_valid_bar(b) for b in pair) or pair[1].close != bar.close):
            self.status = "missing_confirmation"
            return
        if pair[1].close > pair[0].low - TICK:
            self.status = "rejected"
            return
        self._signal = PriorHighSignal(day.isoformat(), datetime.fromtimestamp(close, UTC),
                                       levels.high, levels.low, bar.high, bar.close, pair[0].low)
        self.status = "confirmed"

    def candidate(self, now: datetime) -> PriorHighSignal | None:
        signal = self._signal
        if signal is None or now.utcoffset() is None:
            return None
        age = (now - signal.closed_at).total_seconds()
        if age > MAX_AGE:
            self._signal = None
            self.status = "expired"
            return None
        return signal if age >= 0 else None
