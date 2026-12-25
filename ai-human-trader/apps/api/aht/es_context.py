"""Decision-time ES prices from the independent NinjaTrader market-data stream."""

from collections import deque
from datetime import datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from .contracts import Expiry, Model, PositivePrice, Tick

MAX_AGE = timedelta(seconds=4)
TICK = 0.25
INSTRUCTION = (
    " quote.es_context reports ES Last and price changes over 15 and 60 seconds in ES ticks (0.25 points). "
    "Use ES as supporting context for NQ, especially on tentative breakouts: describe agreement or divergence "
    "alongside the observed NQ structure. ES alone must never cause a WAIT or an entry. "
    "For BUY, SELL and WAIT, return es_effect as a short factual Hebrew explanation of its role, "
    "or say it had no effect. Only cite the ES horizons supplied."
)


class EsContract(Model):
    instrument: Literal["ES"]
    contract_expiry: Expiry
    tick_size: Literal[0.25]
    point_value: Literal[50]


class EsBatch(Model):
    contract: EsContract
    continuity_lost: bool = False
    ticks: list[Tick] = Field(min_length=1, max_length=1024)

    @model_validator(mode="after")
    def ordered_prices(self) -> "EsBatch":
        if any(a.timestamp > b.timestamp for a, b in zip(self.ticks, self.ticks[1:])):
            raise ValueError("ES ticks must be ordered")
        if any(abs(tick.last / TICK - round(tick.last / TICK)) > 1e-6 for tick in self.ticks):
            raise ValueError("ES price is off the tick grid")
        return self


class EsContext(Model):
    expiry: Expiry
    at: AwareDatetime
    last: PositivePrice
    change_15s_ticks: int | None
    change_60s_ticks: int | None


class EsTape:
    def __init__(self, expiry: str):
        self.expiry = expiry
        # Four samples per second leave room for both time horizons and feed jitter.
        self.samples: deque[tuple[datetime, float]] = deque(maxlen=360)

    def accept(self, batch: EsBatch, now: datetime, correction_ms: int) -> int:
        if batch.contract.contract_expiry != self.expiry:
            raise ValueError("ES expiry must match the NQ contract month")
        correction = timedelta(milliseconds=correction_ms)
        if batch.continuity_lost:
            self.samples.clear()
        accepted = 0
        for tick in batch.ticks:
            at = tick.timestamp - correction
            if not -timedelta(seconds=1) <= now - at <= MAX_AGE:
                continue
            if self.samples:
                previous = self.samples[-1][0]
                if at < previous:
                    continue
                if at - previous > MAX_AGE:
                    self.samples.clear()
                elif int(at.timestamp() * 4) == int(previous.timestamp() * 4):
                    self.samples.pop()
            self.samples.append((at, tick.last))
            accepted += 1
        return accepted

    def context(self, as_of: datetime, now: datetime) -> EsContext | None:
        current = self._nearest(as_of)
        if current is None or not timedelta(0) <= now - current[0] <= MAX_AGE:
            return None
        short = self._nearest(as_of - timedelta(seconds=15))
        slow = self._nearest(as_of - timedelta(seconds=60))
        if short is None and slow is None:
            return None
        at, last = current
        return EsContext(expiry=self.expiry, at=at, last=last,
                         change_15s_ticks=round((last - short[1]) / TICK) if short else None,
                         change_60s_ticks=round((last - slow[1]) / TICK) if slow else None)

    def _nearest(self, as_of: datetime) -> tuple[datetime, float] | None:
        for at, last in reversed(self.samples):
            if at <= as_of:
                return (at, last) if as_of - at <= MAX_AGE else None
        return None
