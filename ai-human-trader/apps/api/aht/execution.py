from datetime import date, datetime, timedelta
from typing import Literal, Protocol

from pydantic import Field

from .contracts import Action, Config, Contract, Mode, Model, Proposal, Tick, trading_day, within_hours

Side = Literal["LONG", "SHORT"]


class Entry(Model):
    proposal: Proposal
    contract: Contract
    config: Config
    remaining: int
    submitted: datetime
    reference: float
    evidence: list[str]
    input_context: dict[str, object]
    model: str
    prompt: str

    @property
    def side(self) -> Side:
        return "LONG" if self.proposal.action == Action.LONG else "SHORT"


class Lot(Model):
    id: str
    quantity: int
    price: float
    tp: float
    sl: float
    opened: datetime
    slippage_ticks: float
    mfe_ticks: float = 0
    mae_ticks: float = 0


class Close(Model):
    lot: Lot
    price: float
    timestamp: datetime
    reason: str
    gross: float
    commission: float

    @property
    def net(self) -> float:
        return self.gross - self.commission


class Account(Model):
    day: date | None = None
    realized: float = 0.0
    trades: int = 0
    losses: int = 0
    last_exit: datetime | None = None
    entry: Entry | None = None
    lots: list[Lot] = Field(default_factory=list)
    closes: list[Close] = Field(default_factory=list)
    recent_ids: list[str] = Field(default_factory=list)
    circuit: bool = False

    def roll(self, moment: datetime) -> None:
        day = trading_day(moment)
        if day != self.day:
            self.day, self.realized, self.trades, self.losses = day, 0.0, 0, 0

    def mark(self, tick: Tick | None) -> float | None:
        if not self.lots or self.entry is None:
            return 0.0
        if tick is None or tick.bid is None or tick.ask is None:
            return None
        direction = 1 if self.entry.side == "LONG" else -1
        price = tick.bid if direction == 1 else tick.ask
        return sum(((price - lot.price) * direction * self.entry.contract.point_value
                    - 2 * self.entry.config.commission_per_side) * lot.quantity for lot in self.lots)


def executable(tick: Tick, side: Side) -> float | None:
    return tick.ask if side == "LONG" else tick.bid


def validate_risk(config: Config, account: Account, contract: Contract, tick: Tick,
                  proposal: Proposal, now: datetime) -> str | None:
    if proposal.action not in (Action.LONG, Action.SHORT):
        return "decision_has_no_entry"
    if config.mode not in (Mode.SIMULATION, Mode.MARKET_REPLAY):
        return "mode_disallows_orders"
    if account.circuit:
        return "circuit_breaker"
    if account.entry or account.lots:
        return "position_or_open_order_exists"
    if proposal.decision_id in account.recent_ids:
        return "duplicate_decision"
    if (contract.instrument, contract.contract_expiry) != (config.instrument, config.contract_expiry) or (
        proposal.instrument, proposal.contract_expiry
    ) != (contract.instrument, contract.contract_expiry):
        return "contract_mismatch"
    if not _fresh(tick, proposal, config, now):
        return "stale_data_or_decision"
    if config.news_filter:
        return "news_calendar_unavailable"
    if not within_hours(config, now):
        return "outside_trading_hours"
    if config.direction not in ("BOTH", proposal.action):
        return "direction_disabled"
    if proposal.confidence_score < config.confidence:
        return "below_minimum_confidence"
    if account.trades >= config.max_trades or account.losses >= config.max_consecutive_losses:
        return "daily_trade_or_loss_streak_limit"
    if account.last_exit and (now - account.last_exit).total_seconds() < config.cooldown_s:
        return "cooldown"
    if config.max_daily_profit is not None and account.realized >= config.max_daily_profit:
        return "daily_profit_limit"
    planned = config.contracts * (
        (config.sl_ticks + config.max_slippage_ticks) * contract.tick_value
        + 2 * config.commission_per_side
    )
    if account.realized <= -config.max_daily_loss or planned > config.max_daily_loss + account.realized:
        return "daily_loss_limit"
    if config.sim_slippage_ticks > config.max_slippage_ticks:
        return "simulated_slippage_exceeds_cap"
    side: Side = "LONG" if proposal.action == Action.LONG else "SHORT"
    price = executable(tick, side)
    if price is None or not _acceptable_price(config, contract, tick, proposal, side, price):
        return "spread_or_entry_zone"
    room = proposal.estimated_available_room_ticks
    direction = 1 if side == "LONG" else -1
    assumed_fill = price + direction * config.sim_slippage_ticks * contract.tick_size
    barrier = proposal.nearest_resistance if direction == 1 else proposal.nearest_support
    if room is None or room < config.tp_ticks or (
        barrier is not None and direction * (barrier - assumed_fill) < config.tp_ticks * contract.tick_size
    ):
        return "insufficient_room_to_target"
    invalidation = proposal.invalidation_price
    if invalidation is None or not 0 < direction * (assumed_fill - invalidation) <= (
        config.sl_ticks * contract.tick_size
    ):
        return "stop_does_not_cover_invalidation"
    return None


def _fresh(tick: Tick, proposal: Proposal, config: Config, now: datetime) -> bool:
    return (0 <= (now - tick.timestamp).total_seconds() <= config.max_data_age_s
            and 0 <= (now - proposal.timestamp_utc).total_seconds() <= config.max_decision_age_s
            and proposal.valid_until_utc > now)


def _acceptable_price(config: Config, contract: Contract, tick: Tick, proposal: Proposal,
                      side: Side, price: float) -> bool:
    if tick.bid is None or tick.ask is None or proposal.entry_zone_min is None or proposal.entry_zone_max is None:
        return False
    size = contract.tick_size
    fill_price = price + (1 if side == "LONG" else -1) * config.sim_slippage_ticks * size
    if proposal.invalidation_price is None:
        return False
    direction = 1 if side == "LONG" else -1
    barrier = proposal.nearest_resistance if direction == 1 else proposal.nearest_support
    return ((tick.ask - tick.bid) / size <= config.max_spread_ticks
            and proposal.entry_zone_min <= price <= proposal.entry_zone_max
            and proposal.entry_zone_min <= fill_price <= proposal.entry_zone_max
            and 0 < direction * (fill_price - proposal.invalidation_price) <= config.sl_ticks * size
            and (barrier is None or direction * (barrier - fill_price) >= config.tp_ticks * size))


class ExecutionProvider(Protocol):
    connected: bool

    def reconcile(self, account: Account) -> bool: ...
    def fill(self, entry: Entry, tick: Tick, sequence: int) -> Lot | None: ...


class PaperExecution:
    connected = True

    def reconcile(self, account: Account) -> bool:
        entry = account.entry
        if entry is None:
            return not account.lots and not account.closes
        sign = 1 if entry.side == "LONG" else -1
        step = entry.contract.tick_size
        all_lots = account.lots + [close.lot for close in account.closes]
        return (
            entry.remaining + sum(lot.quantity for lot in all_lots) <= entry.config.contracts
            and len({lot.id for lot in all_lots}) == len(all_lots)
            and all(lot.quantity > 0 and
                    abs(lot.tp - lot.price - sign * entry.config.tp_ticks * step) < 1e-6 and
                    abs(lot.sl - lot.price + sign * entry.config.sl_ticks * step) < 1e-6
                    for lot in all_lots)
        )

    def fill(self, entry: Entry, tick: Tick, sequence: int) -> Lot | None:
        if (entry.remaining <= 0 or tick.timestamp <= entry.submitted
            or tick.timestamp < entry.submitted + timedelta(milliseconds=entry.config.sim_latency_ms)):
            return None
        quote = executable(tick, entry.side)
        if quote is None or not _acceptable_price(
            entry.config, entry.contract, tick, entry.proposal, entry.side, quote
        ):
            return None
        size = entry.contract.tick_size
        sign = 1 if entry.side == "LONG" else -1
        price = round((quote + sign * size * entry.config.sim_slippage_ticks) / size) * size
        slippage = sign * (price - entry.reference) / size
        if slippage > entry.config.max_slippage_ticks:
            return None
        quantity = min(entry.remaining, max(1, int(entry.config.participation * tick.volume)))
        return Lot(id=f"{entry.proposal.decision_id}-{sequence}", quantity=quantity, price=price,
                   tp=price + sign * size * entry.config.tp_ticks,
                   sl=price - sign * size * entry.config.sl_ticks,
                   opened=tick.timestamp, slippage_ticks=slippage)


def close_lots(account: Account, tick: Tick, flatten: bool = False) -> list[Close]:
    entry = account.entry
    if not account.lots or entry is None or tick.bid is None or tick.ask is None:
        return []
    sign = 1 if entry.side == "LONG" else -1
    size = entry.contract.tick_size
    quote = tick.bid if sign == 1 else tick.ask
    slip = entry.config.sim_slippage_ticks * size
    closed: list[Close] = []
    active: list[Lot] = []
    for lot in account.lots:
        move = sign * (quote - lot.price) / size
        lot.mfe_ticks = max(move, lot.mfe_ticks)
        lot.mae_ticks = min(move, lot.mae_ticks)
        if flatten or sign * (quote - lot.sl) <= 0:
            reason, price = ("FLATTEN" if flatten else "STOP_LOSS"), quote - sign * slip
        elif sign * (quote - lot.tp) >= 0:
            reason, price = "TAKE_PROFIT", lot.tp
        else:
            active.append(lot)
            continue
        close = Close(lot=lot, price=price, timestamp=tick.timestamp, reason=reason,
                      gross=sign * (price - lot.price) * entry.contract.point_value * lot.quantity,
                      commission=2 * entry.config.commission_per_side * lot.quantity)
        account.realized += close.net
        closed.append(close)
    account.lots = active
    account.closes.extend(closed)
    return closed


def entry_expired(entry: Entry, tick: Tick, now: datetime) -> bool:
    return not _fresh(tick, entry.proposal, entry.config, now) or not within_hours(entry.config, now)
