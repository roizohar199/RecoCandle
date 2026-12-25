from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from .contracts import Config, Source, TickBatch, paper_contract


class MarketDataProvider(Protocol):
    source: Source

    def validate(self, batch: TickBatch, config: Config, now: datetime) -> None: ...


@dataclass(frozen=True)
class SignedMarketData:
    source: Source

    def validate(self, batch: TickBatch, config: Config, now: datetime) -> None:
        reference = paper_contract(config.instrument, config.contract_expiry)
        reported = batch.contract
        if (reported.instrument, reported.contract_expiry) != (reference.instrument, reference.contract_expiry):
            raise ValueError("Bridge contract does not match the selected instrument and expiry")
        if reported.tick_size != reference.tick_size or reported.point_value != reference.point_value:
            raise ValueError("Provider contract values disagree with the supported futures specification")
        if batch.ticks[-1].timestamp.astimezone(UTC) > now + timedelta(seconds=1):
            raise ValueError("Feed timestamp is in the future")
