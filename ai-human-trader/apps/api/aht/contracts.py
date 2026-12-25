from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    model_validator,
)

TIMEFRAMES = {"1h": 3600, "15m": 900, "5m": 300, "1m": 60, "15s": 15}
Timeframe = Literal["1h", "15m", "5m", "1m", "15s"]
Instrument = Literal["NQ", "MNQ"]
Expiry = Annotated[str, Field(pattern=r"^20\d{2}-(03|06|09|12)$")]
PositivePrice = Annotated[FiniteFloat, Field(gt=0, le=10_000_000)]
ShortText = Annotated[str, Field(max_length=700)]
Confidence = Annotated[FiniteFloat, Field(ge=0, le=1)]
CHICAGO = ZoneInfo("America/Chicago")


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True, allow_inf_nan=False)


class Mode(StrEnum):
    SIMULATION = "SIMULATION"
    OBSERVE_ONLY = "OBSERVE_ONLY"
    MARKET_REPLAY = "MARKET_REPLAY"
    LIVE = "LIVE"


class Action(StrEnum):
    WAIT = "WAIT"
    LONG = "LONG"
    SHORT = "SHORT"
    NO_TRADE = "NO_TRADE"


class Source(StrEnum):
    NINJATRADER = "NinjaTrader 8"
    EXTERNAL = "Authorized external feed"
    HISTORICAL = "Historical CSV"
    DEMO = "Synthetic replay"


class State(StrEnum):
    IDLE = "IDLE"
    OBSERVING = "OBSERVING"
    ANALYZING = "ANALYZING"
    WAITING_FOR_CONFIRMATION = "WAITING_FOR_CONFIRMATION"
    ENTRY_PENDING = "ENTRY_PENDING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    POSITION_OPEN = "POSITION_OPEN"
    PROTECTION_PENDING = "PROTECTION_PENDING"
    POSITION_PROTECTED = "POSITION_PROTECTED"
    EXIT_PENDING = "EXIT_PENDING"
    POSITION_CLOSED = "POSITION_CLOSED"
    COOLDOWN = "COOLDOWN"
    PAUSED = "PAUSED"
    ERROR = "ERROR"
    EMERGENCY_STOP = "EMERGENCY_STOP"


class Contract(Model):
    instrument: Instrument
    contract_expiry: Expiry
    tick_size: PositivePrice
    point_value: PositivePrice

    @property
    def tick_value(self) -> float:
        return self.tick_size * self.point_value

    def aligned(self, price: float) -> bool:
        ratio = price / self.tick_size
        return abs(ratio - round(ratio)) < 1e-6


def paper_contract(instrument: Instrument, expiry: str) -> Contract:
    return Contract(instrument=instrument, contract_expiry=expiry, tick_size=0.25,
                    point_value=20 if instrument == "NQ" else 2)


def current_expiry() -> str:
    now = datetime.now(UTC)
    month = 3 * ((now.month + 2) // 3)
    friday = 1 + (4 - date(now.year, month, 1).weekday()) % 7 + 14
    if (now.month, now.day) >= (month, friday):
        month += 3
    return f"{now.year + (month > 12)}-{(month - 1) % 12 + 1:02}"


class Config(Model):
    instrument: Instrument = "NQ"
    contract_expiry: Expiry = Field(default_factory=current_expiry)
    mode: Mode = Mode.SIMULATION
    contracts: int = Field(1, ge=1, le=10)
    maximum_position_size: int = Field(1, ge=1, le=10)
    tp_ticks: int = Field(20, ge=1, le=10_000)
    sl_ticks: int = Field(12, ge=1, le=10_000)
    direction: Literal["LONG", "SHORT", "BOTH"] = "BOTH"
    timeframes: tuple[Timeframe, ...] = Field(("1h", "15m", "5m", "1m", "15s"),
                                              min_length=1, max_length=5)
    confidence: Confidence = 0.70
    max_daily_loss: FiniteFloat = Field(200, gt=0, le=100_000)
    max_daily_profit: FiniteFloat | None = Field(None, gt=0, le=100_000)
    max_trades: int = Field(5, ge=1, le=200)
    max_consecutive_losses: int = Field(3, ge=1, le=200)
    cooldown_s: int = Field(30, ge=0, le=3600)
    session: Literal["RTH", "ETH"] = "RTH"
    trading_start: time = time(8, 30)
    trading_end: time = time(15)
    max_slippage_ticks: int = Field(2, ge=0, le=100)
    max_spread_ticks: int = Field(4, ge=0, le=100)
    max_data_age_s: FiniteFloat = Field(3, ge=0.25, le=60)
    max_decision_age_s: FiniteFloat = Field(8, ge=0.5, le=60)
    max_ai_cost: FiniteFloat = Field(3, gt=0, le=100)
    max_open_positions: Literal[1] = 1
    news_filter: bool = False
    ai_interval_s: FiniteFloat = Field(4, ge=2, le=60)
    sim_latency_ms: int = Field(150, ge=0, le=5000)
    sim_slippage_ticks: int = Field(1, ge=0, le=100)
    commission_per_side: FiniteFloat = Field(2.25, ge=0, le=100)
    participation: FiniteFloat = Field(0.25, gt=0, le=1)

    @model_validator(mode="after")
    def consistent(self) -> "Config":
        if self.trading_start.tzinfo or self.trading_end.tzinfo:
            raise ValueError("Trading hours use CME local wall time")
        if self.trading_start == self.trading_end:
            raise ValueError("Trading session cannot have identical start and end")
        if len(set(self.timeframes)) != len(self.timeframes):
            raise ValueError("Select each timeframe once")
        if self.contracts > self.maximum_position_size:
            raise ValueError("Order quantity exceeds the configured position limit")
        return self


class Tick(Model):
    timestamp: AwareDatetime
    last: PositivePrice
    bid: PositivePrice | None = None
    ask: PositivePrice | None = None
    volume: int = Field(ge=1, le=10_000_000, strict=True)
    aggressor: Literal["BUY", "SELL"] | None = None

    @model_validator(mode="after")
    def valid_book(self) -> "Tick":
        if self.bid is not None and self.ask is not None and self.bid > self.ask:
            raise ValueError("Crossed quote")
        return self


class BookQuote(Model):
    """Timestamped Level I event. It is not a trade and carries no price print or volume."""

    quote_only: Literal[True]
    timestamp: AwareDatetime
    bid: PositivePrice
    ask: PositivePrice
    bid_at: AwareDatetime | None = None
    ask_at: AwareDatetime | None = None

    @property
    def oldest_side(self) -> datetime:
        return min(self.bid_at or self.timestamp, self.ask_at or self.timestamp)

    @model_validator(mode="after")
    def valid_book(self) -> "BookQuote":
        if self.bid > self.ask:
            raise ValueError("Crossed quote")
        if max(self.bid_at or self.timestamp, self.ask_at or self.timestamp) != self.timestamp:
            raise ValueError("A quote must include at least one current side and no future side")
        if (self.timestamp - self.oldest_side).total_seconds() >= 4:
            raise ValueError("Stale quote side")
        return self


class BridgeBatch(Model):
    """Only the authenticated NinjaTrader endpoint accepts a mixed stream."""

    contract: Contract
    ticks: list[Tick | BookQuote] = Field(min_length=1, max_length=256)
    continuity_lost: bool = False

    @model_validator(mode="after")
    def ordered(self) -> "BridgeBatch":
        for event in self.ticks:
            prices = (event.last, event.bid, event.ask) if isinstance(event, Tick) else (event.bid, event.ask)
            if any(not self.contract.aligned(price) for price in prices if price is not None):
                raise ValueError("Price is outside the instrument's tick grid")
        if any(a.timestamp > b.timestamp for a, b in zip(self.ticks, self.ticks[1:])):
            raise ValueError("Events must arrive in chronological order")
        return self


class TickBatch(Model):
    contract: Contract
    ticks: list[Tick] = Field(min_length=1, max_length=256)
    continuity_lost: bool = False

    @model_validator(mode="after")
    def ordered(self) -> "TickBatch":
        if any(a.timestamp > b.timestamp for a, b in zip(self.ticks, self.ticks[1:])):
            raise ValueError("Ticks must arrive in chronological order")
        if any(not self.contract.aligned(price) for tick in self.ticks
               for price in (tick.last, tick.bid, tick.ask) if price is not None):
            raise ValueError("Price is outside the instrument's tick grid")
        return self


class Candle(Model):
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: int
    vwap: float


class Proposal(Model):
    decision_id: str
    snapshot_id: str
    timestamp_utc: AwareDatetime
    instrument: Instrument
    contract_expiry: Expiry
    action: Action
    market_regime: ShortText
    higher_timeframe_bias: ShortText
    market_structure: ShortText
    setup_type: ShortText
    confidence_score: Confidence
    key_observations: list[ShortText] = Field(max_length=8)
    supporting_evidence: list[ShortText] = Field(max_length=8)
    conflicting_evidence: list[ShortText] = Field(max_length=8)
    entry_zone_min: PositivePrice | None
    entry_zone_max: PositivePrice | None
    invalidation_price: PositivePrice | None
    nearest_support: PositivePrice | None
    nearest_resistance: PositivePrice | None
    estimated_available_room_ticks: FiniteFloat | None
    setup_status: ShortText
    entry_trigger: ShortText
    decision_reason: ShortText
    rejection_reason: ShortText | None
    next_observation: ShortText
    valid_until_utc: AwareDatetime

    @model_validator(mode="after")
    def validate_window(self) -> "Proposal":
        if self.timestamp_utc >= self.valid_until_utc:
            raise ValueError("Invalid decision validity window")
        if self.action in (Action.LONG, Action.SHORT) and (
            self.entry_zone_min is None or self.entry_zone_max is None
            or self.entry_zone_min > self.entry_zone_max
        ):
            raise ValueError("Entry requires an ordered price zone")
        return self


def trading_day(moment: datetime) -> date:
    local = moment.astimezone(CHICAGO)
    return local.date() + timedelta(days=local.hour >= 17)


def within_hours(config: Config, moment: datetime) -> bool:
    local = moment.astimezone(CHICAGO)
    clock = local.time()
    if trading_day(moment).weekday() >= 5 or time(16) <= clock < time(17):
        return False
    if config.session == "RTH" and not time(8, 30) <= clock < time(15):
        return False
    if config.trading_start < config.trading_end:
        return config.trading_start <= clock < config.trading_end
    return clock >= config.trading_start or clock < config.trading_end
