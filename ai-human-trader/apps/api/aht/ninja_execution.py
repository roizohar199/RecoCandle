"""Order transport for the local NinjaTrader execution bridge."""

from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock
from time import monotonic
from typing import Literal

from pydantic import AwareDatetime, Field

from .contracts import Contract, Model
from .desktop_risk import chart_quantity
from .tradingview_desktop import (
    BracketUnavailable,
    ChartBinding,
    ChartNotForeground,
    ObservedClick,
    OrderPanel,
    OrdersInProgress,
    Side,
    dated_symbol,
)


class Fill(Model):
    order_id: str = Field(min_length=1, max_length=128)
    price: float = Field(gt=0, allow_inf_nan=False)
    time: str
    callback_at: AwareDatetime | None = None
    commission_per_contract: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class NativeSubmission(Model):
    at: AwareDatetime
    bid: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    ask: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    quote_at: AwareDatetime | None = None


class NativeLeg(Model):
    fill: Fill
    stop_id: str | None = None
    target_id: str | None = None
    stop: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    target: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    protection_confirmed: bool = False
    exit: Fill | None = None
    exit_kind: Literal["Manual", "Take Profit", "Stop Loss", "Unknown"] | None = None


class NativeTrade(Model):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    state: Literal["submitted", "protected", "closed", "rejected", "error"]
    failed: bool = False
    bracket_mode: Literal["shared_average"] | None = None
    submission: NativeSubmission | None = None
    fill: Fill | None = None
    stop_id: str | None = None
    target_id: str | None = None
    stop: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    target: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    protection_confirmed: bool = False
    exit: Fill | None = None
    exit_kind: Literal["Manual", "Take Profit", "Stop Loss", "Unknown"] | None = None
    legs: list[NativeLeg] = Field(default_factory=list, max_length=5)


class NativeCommandReceipt(Model):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    reason: Literal["bridge_inactive", "selection_changed", "invalid_command", "duplicate_command",
                    "prior_trade_active", "account_not_flat", "command_expired", "invalid_deadline",
                    "submit_exception", "entry_rejected", "entry_cancelled", "submitted"]


class NativeReport(Model):
    session: str = Field(pattern=r"^[0-9a-f]{32}$")
    account: str = Field(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")
    ready: bool = True  # The legacy Sim101 bridge has no separate order connection.
    quantity: int = Field(default=1, ge=1, le=5, strict=True)
    bracket_mode: Literal["shared_average"] | None = None
    instrument: Literal["NQ"]
    expiry: str = Field(pattern=r"^20[0-9]{2}-(03|06|09|12)$")
    flat: bool
    trade: NativeTrade | None = None
    command_receipt: NativeCommandReceipt | None = None


class NinjaExecution:
    bridge_max_age = 2.0

    def __init__(self, contract: Contract) -> None:
        self.contract = contract
        self._lock = Lock()
        self._report: NativeReport | None = None
        self._last_contact = 0.0
        self._pending: tuple[dict[str, str | int], ObservedClick, float] | None = None
        self._handed_off: str | None = None
        self._dispatch_updates: dict[str, dict[str, str | None]] = {}
        self._last_receipt: NativeCommandReceipt | None = None
        self._missing_ack: str | None = None
        self._armed_binding: ChartBinding | None = None
        self._armed_bracket_mode: str | None = None

    def _binding(self, report: NativeReport) -> ChartBinding:
        return ChartBinding(0, f"ninjatrader://execution/{report.session}", dated_symbol(self.contract),
                            str(report.quantity), report.account)

    def _fresh(self) -> bool:
        return self._report is not None and monotonic() - self._last_contact <= self.bridge_max_age

    def snapshot(self) -> NativeReport | None:
        with self._lock:
            return self._report if self._fresh() else None

    def arm(self, account: str, quantity: int = 1) -> None:
        with self._lock:
            report = self._report
            if (report is None or not self._fresh() or not report.ready or not report.flat
                    or report.account != account or report.quantity != quantity or self._pending or self._handed_off):
                raise ValueError("Confirm the selected NinjaTrader account and quantity after its connection is ready and flat")
            self._armed_binding = self._binding(report)
            self._armed_bracket_mode = report.bracket_mode

    def disarm(self) -> None:
        with self._lock:
            self._armed_binding = None
            self._armed_bracket_mode = None

    def resume_after_reconnect(self) -> ChartBinding | None:
        """Retain the original authorization for a new, idle bridge session."""
        with self._lock:
            report, armed = self._report, self._armed_binding
            if (armed is None or report is None or not self._fresh() or not report.ready or not report.flat
                    or self._pending is not None or self._handed_off is not None
                    or report.bracket_mode != self._armed_bracket_mode):
                return None
            binding = self._binding(report)
            if (binding.page == armed.page or binding.preset != armed.preset
                    or binding.quantity != armed.quantity or binding.symbol != armed.symbol):
                return None
            self._armed_binding = binding
            return binding

    def report(self, message: NativeReport, now: datetime, enabled: bool) -> dict[str, str | int] | None:
        if message.expiry != self.contract.contract_expiry or message.instrument != self.contract.instrument:
            raise ValueError("Unexpected NinjaTrader contract")
        with self._lock:
            if (self._report is not None and self._report.session == message.session
                    and (self._report.account != message.account or self._report.quantity != message.quantity or self._report.bracket_mode != message.bracket_mode)):
                raise ValueError("NinjaTrader changed accounts or quantity without opening a new bridge session")
            if self._fresh() and self._report is not None and self._report.session != message.session:
                raise ValueError("Only one NinjaTrader execution bridge may be attached")
            self._report, self._last_contact = message, monotonic()
            receipt = message.command_receipt
            if receipt is None and message.trade and message.trade.state == "rejected":
                receipt = NativeCommandReceipt(id=message.trade.id, reason="entry_rejected")
            if receipt and receipt != self._last_receipt and receipt.id == self._handed_off:
                self._last_receipt = receipt
                self._dispatch_result(receipt.id, "ninjatrader", receipt.reason, now)
            if self._pending is None:
                return None
            order, current, expires = self._pending
            self._pending = None
            entry_id = str(order["id"])
            reason = None
            if not enabled:
                reason = "execution_disabled"
            elif self._handed_off or not message.flat:
                reason = "account_busy"
            elif not message.ready:
                reason = "bridge_not_ready"
            elif monotonic() >= expires:
                reason = "handoff_expired"
            elif (self._binding(message) != self._armed_binding or order["session"] != message.session
                  or order["account"] != message.account):
                reason = "binding_changed"
            elif not current():
                reason = (current.rejection_reason() if current.rejection_reason else None) or "guard_veto"
            if reason:
                self._dispatch_result(entry_id, "before_handoff", reason, now)
                return None
            self._handed_off = entry_id
            self._dispatch_result(entry_id, "handed_off", None, now)
            if message.bracket_mode is not None:
                order = {**order, "bracket_mode": message.bracket_mode}
            return {**order, "expires_ms": int(now.timestamp() * 1000) + 400}

    def release(self, entry_id: str) -> None:
        with self._lock:
            if self._handed_off == entry_id:
                self._handed_off = None
            if self._pending is not None and self._pending[0]["id"] == entry_id:
                self._pending = None
                self._dispatch_result(entry_id, "before_handoff", "no_bridge_poll", datetime.now(UTC))

    def _dispatch_result(self, entry_id: str, stage: str, reason: str | None, at: datetime) -> None:
        self._dispatch_updates[entry_id] = {"stage": stage, "reason": reason, "at": at.isoformat()}

    def dispatch_updates(self) -> dict[str, dict[str, str | None]]:
        with self._lock:
            return self._dispatch_updates.copy()

    def acknowledge_dispatch_updates(self, saved: dict[str, dict[str, str | None]]) -> None:
        with self._lock:
            for key, update in saved.items():
                if self._dispatch_updates.get(key) is update:
                    self._dispatch_updates.pop(key)

    def dispatched(self, entry_id: str) -> bool:
        with self._lock:
            return self._handed_off == entry_id

    def note_missing_ack(self, entry_id: str, now: datetime) -> None:
        with self._lock:
            if (self._handed_off == entry_id and self._missing_ack != entry_id
                    and (self._last_receipt is None or self._last_receipt.id != entry_id)):
                self._missing_ack = entry_id
                self._dispatch_result(entry_id, "handed_off", "ack_missing", now)

    def bind(self, contract: Contract) -> ChartBinding:
        with self._lock:
            report = self._report
            if contract != self.contract or report is None or not self._fresh() or not report.ready:
                raise ChartNotForeground("Waiting for the NinjaTrader execution bridge")
            binding = self._binding(report)
            if binding != self._armed_binding:
                raise ChartNotForeground("The NinjaTrader account, quantity or bridge session changed. Arm it again.")
            return binding

    def chart_in_foreground(self, binding: ChartBinding) -> bool:
        try:
            return binding == self.bind(self.contract)
        except ChartNotForeground:
            return False

    def check_buttons(self, binding: ChartBinding) -> None:
        if binding != self.bind(self.contract):
            raise ChartNotForeground("The NinjaTrader account changed")

    def order_panel(self, binding: ChartBinding, restore: Callable[[], bool] | None = None) -> OrderPanel:
        report = self.snapshot()
        if report is None or not report.ready or self._binding(report) != binding:
            raise ChartNotForeground("Waiting for the selected NinjaTrader account")
        return OrderPanel(0 if report.flat else 1, ())

    def reserve(self, binding: ChartBinding, side: Side, guard: ObservedClick, entry_id: str) -> OrderPanel | None:
        risk = guard.risk_plan or {}
        quantity = chart_quantity(binding.quantity)
        if (quantity is None or risk.get("quantity", quantity) != quantity
                or risk.get("stop_ticks") != 30 or risk.get("target_ticks") != 30
                or self.contract.instrument != "NQ"):
            raise BracketUnavailable("The NinjaTrader bridge requires 1–5 NQ contracts and a 30/30 bracket")
        with self._lock:
            report = self._report
            if (report is None or not self._fresh() or not report.ready or self._binding(report) != binding
                    or self._armed_binding != binding):
                raise ChartNotForeground("Waiting for the selected NinjaTrader account")
            if not report.flat or self._pending or self._handed_off:
                raise OrdersInProgress("The selected NinjaTrader account has an active order or position")
            if not guard():
                return None
            guard.before_dispatch()
            command: dict[str, str | int] = {"id": entry_id, "session": report.session, "account": report.account,
                                             "side": side, "quantity": quantity}
            self._pending = (command, guard, monotonic() + 1.0)
            self._dispatch_result(entry_id, "queued", None, datetime.now(UTC))
            return OrderPanel(0, ())
